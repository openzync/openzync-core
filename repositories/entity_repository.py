"""Entity repository — interface to the graph backend for entity CRUD.

This repository delegates to a ``GraphBackend`` instance (typically
``FalkorGraphBackend``) for all entity and relationship operations.
Raises ``GraphBackendUnavailableError`` when no backend is available.
"""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import GraphBackendUnavailableError
from packages.graph_backend.interface import GraphBackend

logger = logging.getLogger(__name__)


class EntityRepository:
    """Manages entity nodes and relationships in the knowledge graph.

    Delegates all operations to the configured ``GraphBackend``.

    Args:
        db: An async SQLAlchemy session (request-scoped).
        graph_backend: An initialised ``GraphBackend`` instance.  If
            ``None``, all operations raise ``GraphBackendUnavailableError``.

    Raises:
        GraphBackendUnavailableError: If *graph_backend* is ``None``.
            Callers must resolve the per-user backend via
            ``workers.backend.resolve_graph_backend()`` or inject the backend
            from the API dependency chain.  Silent Postgres fallback is no
            longer supported.
    """

    def __init__(
        self,
        db: AsyncSession,
        graph_backend: GraphBackend | None = None,
    ) -> None:
        self._db = db
        if graph_backend is None:
            raise GraphBackendUnavailableError(
                "EntityRepository requires a graph_backend. "
                "Callers must resolve the per-user backend via "
                "workers.backend.resolve_graph_backend() "
                "or inject the backend from the API dependency chain. "
                "This is a non-negotiable enforcement — "
                "silent Postgres fallback is no longer supported."
            )
        self._backend = graph_backend

    # ── Entity CRUD ───────────────────────────────────────────────────────────

    async def upsert_entity(
        self,
        user_id: UUID,
        project_id: UUID,
        name: str,
        entity_type: str,
        summary: str | None = None,
    ) -> dict:
        """Create or update an entity (upsert by user_id + name).

        Delegates to the graph backend which uses ``ON CONFLICT DO UPDATE``
        on ``(user_id, name)`` — the unique constraint added in
        migration 0012 ensures no duplicates.

        Raises:
            GraphBackendUnavailableError: If the graph backend is not
                configured or the operation fails.
        """
        if self._backend is None:
            raise GraphBackendUnavailableError(
                "Graph backend is not configured for this user."
            )

        # Exact-name pre-check (the backends' MERGE key): drives the
        # created/existing/updated classification below.
        existing = await self._get_exact_entity(user_id, project_id, name)
        action = "created"
        changed_fields: list[str] = []

        if existing is not None:
            action = "existing"
            # Detect what would change
            if existing.get("type") != entity_type:
                # Only flag if the new type is more specific
                if existing.get("type") == "Custom" and entity_type != "Custom":
                    changed_fields.append("entity_type")
            if summary and existing.get("summary", "") != summary:
                changed_fields.append("summary")
            if changed_fields:
                action = "updated"

        try:
            entity = await self._backend.create_entity(
                user_id=user_id,
                project_id=project_id,
                name=name,
                entity_type=entity_type,
                summary=summary,
            )
            # Surface the pre-upsert classification (created / existing /
            # updated) on the returned node so callers can tell a newly
            # created entity from an updated one without a second lookup.
            entity["action"] = action
            logger.info(
                "entity_repository.entity_upserted",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "entity_name": name,
                    "entity_type": entity_type,
                    "entity_id": entity.get("id"),
                    "action": action,
                    "changed_fields": ",".join(changed_fields)
                    if changed_fields
                    else None,
                },
            )
            return entity
        except Exception as exc:
            logger.error(
                "entity_repository.upsert_entity_failed",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "entity_name": name,
                    "entity_type": entity_type,
                    "action": action,
                },
                exc_info=True,
            )
            raise GraphBackendUnavailableError(
                "Entity repository operation failed: upsert_entity."
            ) from exc

    async def _get_exact_entity(
        self,
        user_id: UUID,
        project_id: UUID,
        name: str,
    ) -> dict | None:
        """Find an entity by exact normalized name — the backends' MERGE key.

        Both graph backends upsert on ``name.lower().strip()`` only (type
        is an attribute, upgraded Custom→specific on match; SurrealDB
        ``create_entity`` / FalkorDB ``MERGE (n:Entity {name})``), so the
        created/existing decision must key on that exact normalized name.
        The fuzzy substring match in :meth:`get_entity_by_name` would
        call a brand-new "Alice" node "existing" because "Alice Johnson"
        matched, and would miss that the backend is about to CREATE.
        Type is deliberately not part of the match: a same-name node with
        a different type is the node the backend will update, and the
        caller's changed-fields diff flags the type upgrade.

        Residual: recall is still BM25 top-10 search, and the check races
        concurrent writers — a node the search misses (or a rival run
        creating between check and upsert) reads as "created".

        Args:
            user_id: Tenant scope.
            project_id: Project scope.
            name: Entity name to match exactly (normalized here).

        Returns:
            The entity dict on an exact normalized-name match, else ``None``.

        Raises:
            GraphBackendUnavailableError: If the backend search fails.
        """
        if self._backend is None:
            raise GraphBackendUnavailableError(
                "Graph backend is not configured for this user."
            )

        try:
            results = await self._backend.search_entities(
                user_id=user_id,
                project_id=project_id,
                query=name,
                limit=10,
            )
        except Exception as exc:
            logger.error(
                "entity_repository.get_exact_entity_failed",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "entity_name": name,
                },
                exc_info=True,
            )
            raise GraphBackendUnavailableError(
                "Entity repository operation failed: get_exact_entity."
            ) from exc
        normalized = name.strip().lower()
        for result in results:
            if (
                isinstance(result, dict)
                and str(result.get("name") or "").strip().lower() == normalized
            ):
                return result
        return None

    async def get_entity_by_name(
        self,
        user_id: UUID,
        project_id: UUID,
        name: str,
    ) -> dict | None:
        """Find an entity by name using fuzzy (contains) matching.

        The LLM often extracts full names ("Alice Johnson") for entities
        but uses shorter variants ("Alice") in relationship references.
        This method uses substring matching to handle these cases.

        Returns:
            The entity dict if found, ``None`` if no match exists.

        Raises:
            GraphBackendUnavailableError: If the graph backend is not
                configured or the search operation fails.
        """
        if self._backend is None:
            raise GraphBackendUnavailableError(
                "Graph backend is not configured for this user."
            )

        try:
            results = await self._backend.search_entities(
                user_id=user_id,
                project_id=project_id,
                query=name,
                limit=10,
            )
            name_lower = name.lower().strip()
            # First pass: exact match (highest confidence)
            for r in results:
                if r.get("name", "").lower().strip() == name_lower:
                    return r
            # Second pass: contains match (handles "Alice" inside "Alice Johnson")
            for r in results:
                if name_lower in r.get("name", "").lower():
                    return r
            # Third pass: reversed contains (handles "Alice Johnson" searching for "Alice J")
            for r in results:
                if r.get("name", "").lower().strip() in name_lower:
                    return r
            return None
        except Exception as exc:
            logger.error(
                "entity_repository.get_entity_by_name_failed",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "entity_name": name,
                },
                exc_info=True,
            )
            raise GraphBackendUnavailableError(
                "Entity repository operation failed: get_entity_by_name."
            ) from exc

    # ── Relationship CRUD ──────────────────────────────────────────────────────

    async def upsert_relationship(
        self,
        subject: str,
        predicate: str,
        obj: str,
        user_id: UUID,
        project_id: UUID,
    ) -> dict | None:
        """Create a relationship between two entities by name.

        Looks up both entities by name, then creates a directed edge.

        Returns:
            The relationship dict if created, ``None`` if either endpoint
            entity is not found in the graph.

        Raises:
            GraphBackendUnavailableError: If the graph backend is not
                configured or the operation fails.
        """
        if self._backend is None:
            raise GraphBackendUnavailableError(
                "Graph backend is not configured for this user."
            )

        # Look up both endpoints by name
        subject_node = await self.get_entity_by_name(user_id, project_id, subject)
        if subject_node is None:
            logger.warning(
                "entity_repository.relationship_subject_not_found",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "subject": subject,
                },
            )
            return None

        object_node = await self.get_entity_by_name(user_id, project_id, obj)
        if object_node is None:
            logger.warning(
                "entity_repository.relationship_object_not_found",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "object": obj,
                },
            )
            return None

        # Create relationship
        try:
            # Both backends MERGE edges by (source, type, target) and
            # return the EXISTING edge id on re-mention, so callers cannot
            # distinguish created-vs-existing from the result alone.
            # Pre-check the subject's outgoing edges for this predicate
            # and flag additions on the returned dict (additive key —
            # existing keys/None contract unchanged). Residual: two
            # concurrent runs can both pass the check (no cross-run lock),
            # and >200 same-predicate edges overflow the single page.
            edges_page = await self._backend.list_entity_edges(
                user_id=user_id,
                project_id=project_id,
                entity_id=UUID(subject_node["id"]),
                predicate=predicate,
                limit=200,
            )
            edge_items = (
                edges_page.get("items") if isinstance(edges_page, dict) else []
            )
            edge_existed = isinstance(edge_items, list) and any(
                isinstance(edge, dict)
                and str(edge.get("source_id") or "") == str(subject_node["id"])
                and str(edge.get("target_id") or "") == str(object_node["id"])
                for edge in edge_items
            )
            relationship = await self._backend.create_relationship(
                user_id=user_id,
                project_id=project_id,
                source_id=UUID(subject_node["id"]),
                target_id=UUID(object_node["id"]),
                relationship_type=predicate,
            )
            relationship["created"] = not edge_existed
            logger.info(
                "entity_repository.relationship_created",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "subject": subject,
                    "predicate": predicate,
                    "object": obj,
                    "edge_id": relationship.get("id"),
                },
            )
            return relationship
        except Exception as exc:
            logger.error(
                "entity_repository.upsert_relationship_failed",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "subject": subject,
                    "predicate": predicate,
                    "object": obj,
                },
                exc_info=True,
            )
            raise GraphBackendUnavailableError(
                "Entity repository operation failed: upsert_relationship."
            ) from exc
