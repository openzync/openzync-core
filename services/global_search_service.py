"""Global search service — cross-resource search across user-scoped entities.

Fans out to three repository ILIKE legs (projects, users, sessions) scoped
to the authenticated user's scope and membership, then merges and
sorts — the service keeps merge/sort only, no SQL.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from repositories.project_repository import ProjectRepository
from repositories.session_repository import SessionRepository
from repositories.user_repository import UserRepository
from schemas.search import GlobalSearchItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import async_sessionmaker

logger = logging.getLogger(__name__)


class GlobalSearchService:
    """Search across projects, users, and sessions within a user scope.

    Queries are scoped by ``user_id`` and (for projects/sessions) by
    ``user_id`` membership, so results only include resources the
    authenticated user can access.
    """

    def __init__(
        self,
        db: AsyncSession,
        user_id: UUID,
        session_factory: (
            Callable[[], Awaitable[AsyncSession]]
            | async_sessionmaker[AsyncSession]
            | None
        ) = None,
    ) -> None:
        self._db = db
        self._user_id = user_id
        self._session_factory = session_factory

    async def search(
        self, query: str, limit: int = 10, sort: str = "relevance"
    ) -> list[GlobalSearchItem]:
        """Run a global search across projects, users, and sessions.

        Args:
            query: The search query string (used in ILIKE patterns).
            limit: Maximum total results across all entity types.
            sort: ``"relevance"`` (type then label alphabetically) or
                ``"recent"`` (``created_at DESC`` across all types,
                applied server-side; ``created_at`` is sort-only and
                never leaves the server in the response shape).

        Returns:
            A flat list of :class:`GlobalSearchItem` sorted by type then
            label alphabetically (relevance) or by recency (recent).
        """
        if sort not in ("relevance", "recent"):
            from core.exceptions import ValidationError

            raise ValidationError(f"Invalid sort: {sort!r}")
        pattern = f"%{query}%"
        # Full limit per leg (not limit // 3) — merging truncated legs
        # would drop the true top-N; the merge below re-applies the cap.

        if self._session_factory is None:
            # No factory (no app state in unit context) — one AsyncSession
            # allows only one in-flight operation, so the legs run
            # sequentially, never via asyncio.gather on the shared session.
            p_results = await self._search_projects(pattern, limit)
            u_results = await self._search_users(pattern, limit)
            s_results = await self._search_sessions(pattern, limit)
        else:
            # One sibling session per leg, then gather — sharing a single
            # AsyncSession across gather corrupts results.
            async def _leg(
                leg: Callable[
                    [AsyncSession],
                    Awaitable[list[tuple[GlobalSearchItem, str]]],
                ],
            ) -> list[tuple[GlobalSearchItem, str]]:
                async with self._session_factory() as leg_db:  # type: ignore[union-attr]
                    return await leg(leg_db)

            p_results, u_results, s_results = await asyncio.gather(
                _leg(
                    lambda leg_db: self._search_projects(
                        pattern, limit, db=leg_db
                    )
                ),
                _leg(
                    lambda leg_db: self._search_users(pattern, limit, db=leg_db)
                ),
                _leg(
                    lambda leg_db: self._search_sessions(
                        pattern, limit, db=leg_db
                    )
                ),
            )

        # Recency is a local sort key — never instance state (a shared
        # service across requests would leak rows between tenants).
        all_results: list[tuple[GlobalSearchItem, str]] = [
            *p_results,
            *u_results,
            *s_results,
        ]
        if sort == "recent":
            all_results.sort(key=lambda r: (r[1], r[0].id), reverse=True)
            return [item for item, _ in all_results[:limit]]
        merged = [item for item, _ in all_results]
        merged.sort(key=lambda r: (r.type, r.label))
        return merged[:limit]

    # ── Private query methods (service keeps merge/sort only) ─────────────

    @staticmethod
    def _created_iso(row: dict) -> str:
        """Sort-only ``created_at`` ISO for one result row (``""`` when missing)."""
        created = row["created_at"]
        return created.isoformat() if created else ""

    async def _search_projects(
        self, pattern: str, limit: int, db: AsyncSession | None = None
    ) -> list[tuple[GlobalSearchItem, str]]:
        """Search projects the user is a member of."""
        rows = await ProjectRepository(db if db is not None else self._db).search_member_projects(
            self._user_id, pattern, limit
        )
        return [
            (
                GlobalSearchItem(
                    type="project",
                    id=row["id"],
                    label=row["name"],
                    subtitle=row["description"],
                    href=f"/projects/{row['id']}",
                ),
                self._created_iso(row),
            )
            for row in rows
        ]

    async def _search_users(
        self, pattern: str, limit: int, db: AsyncSession | None = None
    ) -> list[tuple[GlobalSearchItem, str]]:
        """Search users in the same scope."""
        rows = await UserRepository(db if db is not None else self._db).search_by_pattern(
            self._user_id, pattern, limit
        )
        # Prefer email as label when both name and email exist.
        return [
            (
                GlobalSearchItem(
                    type="user",
                    id=row["id"],
                    label=row["email"]
                    if row["email"]
                    else row["name"] or row["external_id"] or row["id"],
                    subtitle=row["name"] if row["email"] else None,
                    href=f"/users/{row['id']}",
                ),
                self._created_iso(row),
            )
            for row in rows
        ]

    async def _search_sessions(
        self, pattern: str, limit: int, db: AsyncSession | None = None
    ) -> list[tuple[GlobalSearchItem, str]]:
        """Search sessions within projects the user is a member of."""
        rows = await SessionRepository(db if db is not None else self._db).search_member_sessions(
            self._user_id, pattern, limit
        )
        return [
            (
                GlobalSearchItem(
                    type="session",
                    id=row["id"],
                    label=row["external_id"],
                    subtitle=row["project_name"],
                    href=f"/projects/{row['project_id']}/sessions/{row['id']}",
                ),
                self._created_iso(row),
            )
            for row in rows
        ]
