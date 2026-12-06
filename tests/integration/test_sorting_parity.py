"""Sorting + cursor parity guards — one shape per list surface.

Approved decision: STRICT PG decoder (fail-closed). Every cursor-issuing
surface embeds ``sort_by:sort_dir`` in its cursor and rejects a cursor from
a different sort (or a stale shape) with 422. Offset-paginated surfaces
(projects, audit-logs, api-keys, facts-at-time, fact-history) have no
cursor, so their guard is default-order + sort-flip + invalid-422.

Per-surface defaults (do not change without an ADR):

- users: created_at/desc (external_id, name, email, created_at; keyset)
- sessions: created_at/desc (external_id, created_at, updated_at; keyset)
- messages: sequence_number/asc locked (sequence_number, created_at; v1)
- session facts: created_at/desc (created_at, confidence, subject; offset)
- project facts: valid_from/desc (valid_from, created_at, ...; offset)
- fact history: at_time/desc (at_time only; offset)
- search / context: relevance default (relevance, recent; no cursor)
- projects: created_at/desc (name, created_at, updated_at; offset)
- audit-logs: created_at/desc (created_at, action, ...; offset)
- api-keys: created_at/desc (name, created_at, last_used_at; no paging)
- observations (PG): created_at/asc (name=content, created_at; keyset)
- graph nodes (PG): created_at/asc (name, created_at, entity_type; keyset)
- graph edges (PG): created_at/desc (created_at, predicate; keyset)

``*`` session/project fact history reads use offset pagination; the
cursor-mismatch guard does not apply to them.

Graph nodes/edges over HTTP hit the FalkorDB backend (offset cursors,
sort-safe, lenient) — the STRICT PG assertions live at the backend level
here (``TestGraphNodesPGParity``, ``TestGraphEdgesPGParity``,
``TestObservationsPGParity``) and the Falkor leniency is pinned in
``test_graph_queries.py``. Backend-level tests assert
``ValidationError`` (the exception the HTTP layer maps to 422).

References (untouched): ``test_user_repository.py`` codec roundtrip,
``test_episode_repository.py`` episode cursor anchor,
``tests/unit/core/test_cursor.py`` versioned-envelope anchor.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text as sa_text

from core.exceptions import ValidationError
from core.sorting import SortSpec

pytestmark = pytest.mark.integration

STALE_CURSOR = "eyJub2RlX2lkIjogImFiYyJ9"  # base64 {"node_id": "abc"}


# ── Shared helpers ──────────────────────────────────────────────────────────


def _jwt_client(isolated_app: Any, jwt: str) -> AsyncClient:
    """Build an ad-hoc JWT-authenticated client for the isolated app."""
    from tests.integration.conftest import asgi_transport

    transport = asgi_transport(isolated_app)
    client = AsyncClient(transport=transport, base_url="http://test")
    client.headers["Authorization"] = f"Bearer {jwt}"
    return client


async def _seed_episodes(
    isolated_app: Any,
    project_id: UUID,
    session_id: UUID,
    user_id: UUID,
    contents: tuple[str, ...],
) -> list[Any]:
    """Insert episodes with known content via the repository; return rows."""
    from repositories.episode_repository import EpisodeRepository

    async with isolated_app.state.db_session_factory() as db:
        repo = EpisodeRepository(db)
        episodes = await repo.batch_create(
            project_id=project_id,
            session_id=session_id,
            user_id=user_id,
            messages=[{"role": "user", "content": c, "metadata": {}} for c in contents],
        )
        await db.commit()
        return episodes


async def _seed_facts(
    isolated_app: Any,
    project_id: UUID,
    user_id: UUID,
    specs: list[dict[str, Any]],
    source_episode_id: UUID | None = None,
) -> list[Any]:
    """Insert facts with known subjects/valid_from via the repository."""
    from repositories.fact_repository import FactRepository

    async with isolated_app.state.db_session_factory() as db:
        repo = FactRepository(db)
        facts = []
        for s in specs:
            # Commit per row: ``created_at``/``valid_from`` default to
            # ``now()`` (transaction start), so a single commit would tie
            # all rows and the random-UUID tiebreak would scramble the
            # default order. Separate transactions give distinct stamps.
            facts.append(
                await repo.create(
                    user_id=user_id,
                    project_id=project_id,
                    content=s["content"],
                    subject=s["subject"],
                    predicate=s.get("predicate", "relates_to"),
                    obj=s.get("object", "thing"),
                    confidence=s.get("confidence", 0.9),
                    source_episode_id=source_episode_id,
                    # note: sort order never depends on provenance; session
                    # scoping joins through the source episode row.
                    valid_from=s.get("valid_from"),
                )
            )
            await db.commit()
        return facts


# ═══════════════════════════════════════════════════════════════════════════
# Users — default created_at/desc, keyset cursor
# ═══════════════════════════════════════════════════════════════════════════


class TestUsersParity:
    """Parity for ``GET /v1/users`` (default created_at/desc)."""

    _NAMES = ("parity-u-bravo", "parity-u-alpha", "parity-u-charlie")

    async def _seed(self, isolated_superadmin_client: AsyncClient) -> list[dict[str, Any]]:
        """Create three users; return rows in creation order."""
        rows = []
        for ext in self._NAMES:
            resp = await isolated_superadmin_client.post(
                "/v1/users", json={"external_id": ext}
            )
            assert resp.status_code == 201, resp.text
            rows.append(resp.json())
        return rows

    @pytest.mark.asyncio
    async def test_default_order_is_created_at_desc(
        self, isolated_superadmin_client: AsyncClient
    ) -> None:
        """No sort → newest first (creation order reversed)."""
        await self._seed(isolated_superadmin_client)
        resp = await isolated_superadmin_client.get(
            "/v1/users", params={"search": "parity-u-", "limit": 10}
        )
        assert resp.status_code == 200, resp.text
        got = [u["external_id"] for u in resp.json()["data"]]
        assert got == list(reversed(self._NAMES))

    @pytest.mark.asyncio
    async def test_sort_by_external_id_flips(
        self, isolated_superadmin_client: AsyncClient
    ) -> None:
        """?sort_by=external_id asc/desc flips the exact sequence."""
        await self._seed(isolated_superadmin_client)
        params = {"search": "parity-u-", "limit": 10}
        asc = await isolated_superadmin_client.get(
            "/v1/users", params={**params, "sort_by": "external_id", "sort_dir": "asc"}
        )
        desc = await isolated_superadmin_client.get(
            "/v1/users", params={**params, "sort_by": "external_id", "sort_dir": "desc"}
        )
        assert asc.status_code == 200 and desc.status_code == 200
        asc_ids = [u["external_id"] for u in asc.json()["data"]]
        desc_ids = [u["external_id"] for u in desc.json()["data"]]
        assert asc_ids == sorted(self._NAMES)
        assert desc_ids == sorted(self._NAMES, reverse=True)

    @pytest.mark.asyncio
    async def test_invalid_sort_by_is_422(
        self, isolated_superadmin_client: AsyncClient
    ) -> None:
        """?sort_by=bogus → 422 (Literal whitelist at the router)."""
        resp = await isolated_superadmin_client.get("/v1/users", params={"sort_by": "bogus"})
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_stale_cursor_under_new_sort_is_422(
        self, isolated_superadmin_client: AsyncClient
    ) -> None:
        """Cursor from the default sort reused under a new sort → 422."""
        await self._seed(isolated_superadmin_client)
        page1 = await isolated_superadmin_client.get(
            "/v1/users", params={"search": "parity-u-", "limit": 1}
        )
        cursor = page1.json()["next_cursor"]
        assert cursor is not None
        resp = await isolated_superadmin_client.get(
            "/v1/users",
            params={
                "search": "parity-u-",
                "limit": 1,
                "cursor": cursor,
                "sort_by": "external_id",
                "sort_dir": "asc",
            },
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_stale_shape_cursor_is_422(
        self, isolated_superadmin_client: AsyncClient
    ) -> None:
        """Legacy ``{"node_id"}`` cursor shape → 422 (strict decoder)."""
        resp = await isolated_superadmin_client.get(
            "/v1/users", params={"cursor": STALE_CURSOR}
        )
        assert resp.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Sessions — default created_at/desc, keyset cursor
# ═══════════════════════════════════════════════════════════════════════════


class TestSessionsParity:
    """Parity for ``GET /v1/projects/{pid}/sessions``."""

    _EXTS = ("parity-sess-01", "parity-sess-02", "parity-sess-03")

    async def _seed(self, isolated_auth_client: AsyncClient, pid: UUID) -> None:
        for ext in self._EXTS:
            resp = await isolated_auth_client.post(
                f"/v1/projects/{pid}/sessions", json={"external_id": ext}
            )
            assert resp.status_code == 201, resp.text

    @pytest.mark.asyncio
    async def test_default_order_is_created_at_desc(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """No sort → newest session first."""
        await self._seed(isolated_auth_client, isolated_project_id)
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions", params={"limit": 50}
        )
        assert resp.status_code == 200, resp.text
        got = [s["external_id"] for s in resp.json()["data"]]
        seeded = [e for e in got if e in self._EXTS]
        assert seeded == list(reversed(self._EXTS))

    @pytest.mark.asyncio
    async def test_sort_by_external_id_flips(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """?sort_by=external_id asc/desc flips the seeded subsequence."""
        await self._seed(isolated_auth_client, isolated_project_id)
        base = f"/v1/projects/{isolated_project_id}/sessions"
        asc = await isolated_auth_client.get(
            base, params={"sort_by": "external_id", "sort_dir": "asc", "limit": 50}
        )
        desc = await isolated_auth_client.get(
            base, params={"sort_by": "external_id", "sort_dir": "desc", "limit": 50}
        )
        assert asc.status_code == 200 and desc.status_code == 200
        asc_seeded = [
            s["external_id"]
            for s in asc.json()["data"]
            if s["external_id"] in self._EXTS
        ]
        desc_seeded = [
            s["external_id"]
            for s in desc.json()["data"]
            if s["external_id"] in self._EXTS
        ]
        assert asc_seeded == sorted(self._EXTS)
        assert desc_seeded == sorted(self._EXTS, reverse=True)

    @pytest.mark.asyncio
    async def test_invalid_sort_by_is_422(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """?sort_by=bogus → 422."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions",
            params={"sort_by": "bogus"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_stale_cursor_under_new_sort_is_422(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """Default-sort cursor reused under ?sort_by=external_id → 422."""
        await self._seed(isolated_auth_client, isolated_project_id)
        page1 = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions", params={"limit": 1}
        )
        cursor = page1.json()["next_cursor"]
        assert cursor is not None
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions",
            params={
                "limit": 1,
                "cursor": cursor,
                "sort_by": "external_id",
                "sort_dir": "asc",
            },
        )
        assert resp.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Messages — sequence_number/asc LOCKED, versioned cursor (both value schemes)
# ═══════════════════════════════════════════════════════════════════════════


class TestMessagesParity:
    """Parity for ``GET .../sessions/{sid}/messages``.

    The default ``sequence_number/asc`` order is locked (deterministic,
    tie-free). Two cursor value schemes exist: integer ``sequence_number``
    and ISO ``created_at`` — both versioned (``v1:`` envelope, 400 on
    pre-versioning shapes). The unversioned episode-repository scheme
    (``seq|id``) is anchored by ``test_episode_repository.py`` and
    ``tests/unit/core/test_cursor.py`` (untouched).
    """

    _CONTENTS = ("parity-msg-one", "parity-msg-two", "parity-msg-three")

    async def _seed_session(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
        pid: UUID,
    ) -> UUID:
        """Create a session + 3 episodes; return the session UUID."""
        resp = await isolated_auth_client.post(
            f"/v1/projects/{pid}/sessions",
            json={"external_id": "parity-msg-session"},
        )
        assert resp.status_code == 201, resp.text
        sid = UUID(resp.json()["id"])
        await _seed_episodes(
            isolated_app,
            pid,
            sid,
            isolated_org_and_key["user_id"],
            self._CONTENTS,
        )
        return sid

    @pytest.mark.asyncio
    async def test_default_order_is_sequence_asc(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """No sort → sequence_number ascending, consecutive."""
        sid = await self._seed_session(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages",
            params={"limit": 50},
        )
        assert resp.status_code == 200, resp.text
        seqs = [m["sequence_number"] for m in resp.json()["data"]]
        assert len(seqs) == 3
        assert seqs == sorted(seqs)
        assert seqs[2] - seqs[0] == 2

    @pytest.mark.asyncio
    async def test_sort_dir_desc_flips(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=sequence_number&sort_dir=desc reverses the default."""
        sid = await self._seed_session(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        base = f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages"
        default = await isolated_auth_client.get(base, params={"limit": 50})
        flipped = await isolated_auth_client.get(
            base,
            params={"sort_by": "sequence_number", "sort_dir": "desc", "limit": 50},
        )
        assert flipped.status_code == 200
        assert [m["sequence_number"] for m in flipped.json()["data"]] == list(
            reversed([m["sequence_number"] for m in default.json()["data"]])
        )

    @pytest.mark.asyncio
    async def test_created_at_alt_sort(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=created_at exercises the ISO-value cursor scheme → 200."""
        sid = await self._seed_session(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages",
            params={"sort_by": "created_at", "sort_dir": "asc", "limit": 50},
        )
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["data"]) == 3

    @pytest.mark.asyncio
    async def test_invalid_sort_by_is_422(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=bogus → 422."""
        sid = await self._seed_session(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages",
            params={"sort_by": "bogus"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_stale_cursor_under_new_sort_is_422(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """sequence_number cursor reused under ?sort_by=created_at → 422."""
        sid = await self._seed_session(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        page1 = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages",
            params={"limit": 1},
        )
        cursor = page1.json()["next_cursor"]
        assert cursor is not None
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/messages",
            params={
                "limit": 1,
                "cursor": cursor,
                "sort_by": "created_at",
                "sort_dir": "asc",
            },
        )
        assert resp.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Facts — session (created_at/desc), project (valid_from/desc), history (at_time)
# ═══════════════════════════════════════════════════════════════════════════


class TestSessionFactsParity:
    """Parity for ``GET .../sessions/{sid}/facts`` (default created_at/desc)."""

    async def _seed(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
        pid: UUID,
    ) -> UUID:
        resp = await isolated_auth_client.post(
            f"/v1/projects/{pid}/sessions", json={"external_id": "parity-fact-session"}
        )
        assert resp.status_code == 201, resp.text
        sid = UUID(resp.json()["id"])
        episodes = await _seed_episodes(
            isolated_app,
            pid,
            sid,
            isolated_org_and_key["user_id"],
            ("parity fact episode",),
        )
        await _seed_facts(
            isolated_app,
            pid,
            isolated_org_and_key["user_id"],
            [
                {"content": "parity fact one", "subject": "subj_a"},
                {"content": "parity fact two", "subject": "subj_b"},
                {"content": "parity fact three", "subject": "subj_c"},
            ],
            source_episode_id=episodes[0].id,
        )
        return sid

    @pytest.mark.asyncio
    async def test_default_order_is_created_at_desc(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """No sort → newest fact first."""
        sid = await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/facts",
            params={"limit": 50},
        )
        assert resp.status_code == 200, resp.text
        assert [f["subject"] for f in resp.json()["data"]] == [
            "subj_c",
            "subj_b",
            "subj_a",
        ]

    @pytest.mark.asyncio
    async def test_sort_by_subject_flips(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=subject asc/desc flips the exact sequence."""
        sid = await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        base = f"/v1/projects/{isolated_project_id}/sessions/{sid}/facts"
        asc = await isolated_auth_client.get(
            base, params={"sort_by": "subject", "sort_dir": "asc", "limit": 50}
        )
        desc = await isolated_auth_client.get(
            base, params={"sort_by": "subject", "sort_dir": "desc", "limit": 50}
        )
        assert asc.status_code == 200 and desc.status_code == 200
        assert [f["subject"] for f in asc.json()["data"]] == [
            "subj_a",
            "subj_b",
            "subj_c",
        ]
        assert [f["subject"] for f in desc.json()["data"]] == [
            "subj_c",
            "subj_b",
            "subj_a",
        ]

    @pytest.mark.asyncio
    async def test_invalid_sort_by_is_422(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=bogus → 422."""
        sid = await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sid}/facts",
            params={"sort_by": "bogus"},
        )
        assert resp.status_code == 422


class TestProjectFactsParity:
    """Parity for ``GET /v1/projects/{pid}/facts`` (default valid_from/desc)."""

    async def _seed(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
        pid: UUID,
    ) -> None:
        now = datetime.now(UTC)
        await _seed_facts(
            isolated_app,
            pid,
            isolated_org_and_key["user_id"],
            [
                {
                    "content": "parity pfact old",
                    "subject": "psubj_old",
                    "valid_from": now - timedelta(days=2),
                },
                {
                    "content": "parity pfact mid",
                    "subject": "psubj_mid",
                    "valid_from": now - timedelta(days=1),
                },
                {
                    "content": "parity pfact new",
                    "subject": "psubj_new",
                    "valid_from": now,
                },
            ],
        )

    @pytest.mark.asyncio
    async def test_default_order_is_valid_from_desc(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """No sort → largest valid_from first (NOT created_at order)."""
        await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/facts", params={"limit": 50}
        )
        assert resp.status_code == 200, resp.text
        got = [
            f["subject"]
            for f in resp.json()["data"]
            if f["subject"].startswith("psubj_")
        ]
        assert got == ["psubj_new", "psubj_mid", "psubj_old"]

    @pytest.mark.asyncio
    async def test_sort_by_subject_flips(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """?sort_by=subject asc/desc flips the seeded subsequence."""
        await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        base = f"/v1/projects/{isolated_project_id}/facts"
        asc = await isolated_auth_client.get(
            base, params={"sort_by": "subject", "sort_dir": "asc", "limit": 50}
        )
        desc = await isolated_auth_client.get(
            base, params={"sort_by": "subject", "sort_dir": "desc", "limit": 50}
        )
        assert asc.status_code == 200 and desc.status_code == 200
        asc_seeded = [
            f["subject"]
            for f in asc.json()["data"]
            if f["subject"].startswith("psubj_")
        ]
        desc_seeded = [
            f["subject"]
            for f in desc.json()["data"]
            if f["subject"].startswith("psubj_")
        ]
        assert asc_seeded == ["psubj_mid", "psubj_new", "psubj_old"]
        assert desc_seeded == ["psubj_old", "psubj_new", "psubj_mid"]

    @pytest.mark.asyncio
    async def test_invalid_sort_by_is_422(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """?sort_by=bogus → 422."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/facts", params={"sort_by": "bogus"}
        )
        assert resp.status_code == 422


class TestFactHistoryParity:
    """Parity for ``GET .../facts/{fid}/history`` (default at_time/desc).

    Event ordering with live lineage is covered by
    ``test_fact_supersession_api.py`` (untouched); here we pin the sort
    contract on a fact with no events yet.
    """

    @pytest.mark.asyncio
    async def test_history_sort_contract(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Default → 200 with empty events; at_time asc/desc → 200; bogus → 422."""
        resp = await isolated_auth_client.post(
            f"/v1/projects/{isolated_project_id}/sessions",
            json={"external_id": "parity-hist-session"},
        )
        assert resp.status_code == 201, resp.text
        facts = await _seed_facts(
            isolated_app,
            isolated_project_id,
            isolated_org_and_key["user_id"],
            [{"content": "parity hist fact", "subject": "hsubj"}],
        )
        fid = facts[0].id
        base = f"/v1/projects/{isolated_project_id}/facts/{fid}/history"
        default = await isolated_auth_client.get(base)
        assert default.status_code == 200, default.text
        assert default.json()["events"] == []
        for direction in ("asc", "desc"):
            r = await isolated_auth_client.get(
                base, params={"sort_by": "at_time", "sort_dir": direction}
            )
            assert r.status_code == 200, r.text
        bad = await isolated_auth_client.get(base, params={"sort_by": "bogus"})
        assert bad.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Search / context — relevance (default) vs recent
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
async def _wire_graph_backend(isolated_app: Any) -> Any:
    """Attach the dispatcher (lifespan-skipped) for search/context routes."""
    from core.graph_backend import init_dispatcher

    isolated_app.state.graph_backend_dispatcher = init_dispatcher()
    return isolated_app


async def _fake_embed(texts: list[str]) -> list[list[float]]:
    """Neutralise the vector leg with 768-dim zero vectors."""
    return [[0.0] * 768 for _ in texts]


@pytest.fixture(autouse=True)
def _fake_embedding_backend(monkeypatch: Any) -> None:
    """Stub the local embedder for the vector search leg."""
    monkeypatch.setattr("core.embeddings.embed_query", _fake_embed)
    monkeypatch.setattr("core.embeddings.embed_passage", _fake_embed)


class TestSearchParity:
    """Parity for ``GET .../search`` — default ``relevance`` vs ``recent``."""

    _KW = "paritysearchkw"

    async def _seed(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
        pid: UUID,
    ) -> None:
        resp = await isolated_auth_client.post(
            f"/v1/projects/{pid}/sessions",
            json={"external_id": "parity-search-session"},
        )
        assert resp.status_code == 201, resp.text
        sid = UUID(resp.json()["id"])
        await _seed_episodes(
            isolated_app,
            pid,
            sid,
            isolated_org_and_key["user_id"],
            (
                f"{self._KW} first episode",
                f"{self._KW} second episode",
                f"{self._KW} third episode",
            ),
        )

    @pytest.mark.asyncio
    async def test_default_is_relevance_and_recent_matches_set(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Default == explicit relevance (exact order); recent == same set."""
        await self._seed(
            isolated_app,
            isolated_auth_client,
            isolated_org_and_key,
            isolated_project_id,
        )
        base = f"/v1/projects/{isolated_project_id}/search"
        params = {"query": self._KW, "types": "episodes"}
        default = await isolated_auth_client.get(base, params=params)
        relevance = await isolated_auth_client.get(
            base, params={**params, "sort": "relevance"}
        )
        recent = await isolated_auth_client.get(
            base, params={**params, "sort": "recent"}
        )
        assert default.status_code == 200, default.text
        assert relevance.status_code == 200 and recent.status_code == 200
        default_ids = [r["id"] for r in default.json()["results"]]
        assert len(default_ids) == 3
        assert [r["id"] for r in relevance.json()["results"]] == default_ids
        assert sorted(r["id"] for r in recent.json()["results"]) == sorted(default_ids)

    @pytest.mark.asyncio
    async def test_invalid_sort_is_422(
        self, isolated_auth_client: AsyncClient, isolated_project_id: UUID
    ) -> None:
        """?sort=bogus → 422."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/search",
            params={"query": "hello", "sort": "bogus"},
        )
        assert resp.status_code == 422


class TestContextParity:
    """Parity for ``GET .../context`` — default ``relevance`` vs ``recent``."""

    @pytest.mark.asyncio
    async def test_sort_variants_accepted(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """relevance (default) + recent → 200; bogus → 422."""
        resp = await isolated_auth_client.post(
            f"/v1/projects/{isolated_project_id}/sessions",
            json={"external_id": "parity-ctx-session"},
        )
        assert resp.status_code == 201, resp.text
        base = f"/v1/projects/{isolated_project_id}/context"
        for params in (
            {"query": "parity context probe", "format": "json"},
            {"query": "parity context probe", "format": "json", "sort": "relevance"},
            {"query": "parity context probe", "format": "json", "sort": "recent"},
        ):
            r = await isolated_auth_client.get(base, params=params)
            assert r.status_code == 200, f"{params}: {r.text}"
        bad = await isolated_auth_client.get(
            base, params={"query": "parity context probe", "sort": "bogus"}
        )
        assert bad.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Projects — HTTP happy-path list, default created_at/desc, offset paging
# ═══════════════════════════════════════════════════════════════════════════


class TestProjectsParity:
    """Parity for ``GET /v1/projects`` (bare list, offset pagination)."""

    _NAMES = ("sort-parity-proj-b", "sort-parity-proj-a")

    @pytest.mark.asyncio
    async def test_list_happy_path_and_sort_contract(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Happy-path list contains seeds; default desc; name flip; bogus → 422."""
        async with _jwt_client(isolated_app, isolated_org_and_key["jwt"]) as jwt_cli:
            for name in self._NAMES:
                r = await jwt_cli.post("/v1/projects", json={"name": name})
                assert r.status_code == 201, r.text

        resp = await isolated_auth_client.get("/v1/projects", params={"limit": 100})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert isinstance(body, list)
        seeded = [p["name"] for p in body if p["name"] in self._NAMES]
        assert seeded == ["sort-parity-proj-a", "sort-parity-proj-b"]

        asc = await isolated_auth_client.get(
            "/v1/projects",
            params={"sort_by": "name", "sort_dir": "asc", "limit": 100},
        )
        desc = await isolated_auth_client.get(
            "/v1/projects",
            params={"sort_by": "name", "sort_dir": "desc", "limit": 100},
        )
        assert asc.status_code == 200 and desc.status_code == 200
        asc_seeded = [p["name"] for p in asc.json() if p["name"] in self._NAMES]
        desc_seeded = [p["name"] for p in desc.json() if p["name"] in self._NAMES]
        assert asc_seeded == sorted(self._NAMES)
        assert desc_seeded == sorted(self._NAMES, reverse=True)

        bad = await isolated_auth_client.get(
            "/v1/projects", params={"sort_by": "bogus"}
        )
        assert bad.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Audit logs — default created_at/desc, offset paging
# ═══════════════════════════════════════════════════════════════════════════


class TestAuditLogsParity:
    """Parity for ``GET /v1/admin/audit-logs`` (offset pagination, no cursor)."""

    @pytest.mark.asyncio
    async def test_default_desc_and_flip_and_invalid(
        self,
        isolated_app: Any,
        isolated_admin_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Seed entries directly, then: default desc; asc flips; bogus → 422.

        Entries are seeded via the repository — HTTP activity does not
        reliably produce rows in tests (audit persistence is org-config
        gated), and the sort contract is what is pinned here.

        ``GET /v1/admin/audit-logs`` requires ``platform:manage``, which the
        bootstrap member does not carry — grant it here (test-local; the
        fixture stays a plain member everywhere else).
        """
        from core.rbac import invalidate_permissions
        from repositories.audit_log_repository import AuditLogRepository
        from repositories.auth_repository import AuthRepository

        user_id = isolated_org_and_key["user_id"]
        async with isolated_app.state.db_session_factory() as db:
            user = await AuthRepository(db).get_user_by_id(user_id)
            assert user is not None
            user.permissions = sorted(set(user.permissions or []) | {"platform:manage"})
            await db.commit()
        await invalidate_permissions(isolated_app.state.redis, user_id)

        async with isolated_app.state.db_session_factory() as db:
            repo = AuditLogRepository(db)
            for action in ("parity.audit.b", "parity.audit.a", "parity.audit.c"):
                await repo.create(
                    user_id=user_id,
                    actor_id="parity-auditor",
                    actor_type="api_key",
                    action=action,
                    resource_type="parity-audit",
                    resource_id=None,
                    details={},
                    ip_address=None,
                )

        base = "/v1/admin/audit-logs"
        filt = {"resource_type": "parity-audit", "limit": 50}
        default = await isolated_admin_client.get(base, params=filt)
        assert default.status_code == 200, default.text
        items = default.json()["items"]
        assert [i["action"] for i in items] == [
            "parity.audit.c",
            "parity.audit.a",
            "parity.audit.b",
        ]

        asc = await isolated_admin_client.get(
            base, params={**filt, "sort_by": "action", "sort_dir": "asc"}
        )
        desc = await isolated_admin_client.get(
            base, params={**filt, "sort_by": "action", "sort_dir": "desc"}
        )
        assert asc.status_code == 200 and desc.status_code == 200
        assert [i["action"] for i in asc.json()["items"]] == [
            "parity.audit.a",
            "parity.audit.b",
            "parity.audit.c",
        ]
        assert [i["action"] for i in desc.json()["items"]] == [
            "parity.audit.c",
            "parity.audit.b",
            "parity.audit.a",
        ]

        bad = await isolated_admin_client.get(base, params={"sort_by": "bogus"})
        assert bad.status_code == 422

    @pytest.mark.asyncio
    async def test_sitewide_includes_all_owners_actions_and_actor_name(
        self,
        isolated_app: Any,
        isolated_admin_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Sitewide parity under real RLS + HTTP (dictated item 2).

        Seeds one audit row per owner kind — the platform manager
        (``platform:manage`` holder), a second user, and a user-less
        (``user_id=None``) row — then asserts the sitewide read sees all
        three: count parity on the list, the second/NULL-only actions on
        the actions endpoint, and the second user's actor name resolved
        over HTTP (bypass covers display-name resolution, not the
        sliced-ID fallback).
        """
        from core.rbac import invalidate_permissions
        from core.rls import rls_bypass
        from repositories.audit_log_repository import AuditLogRepository
        from repositories.auth_repository import AuthRepository
        from repositories.user_repository import UserRepository

        admin_id = isolated_org_and_key["user_id"]
        async with isolated_app.state.db_session_factory() as db:
            user = await AuthRepository(db).get_user_by_id(admin_id)
            assert user is not None
            user.permissions = sorted(set(user.permissions or []) | {"platform:manage"})
            await db.commit()
        await invalidate_permissions(isolated_app.state.redis, admin_id)

        second_name = "Parity Second Actor"
        async with isolated_app.state.db_session_factory() as db:
            second_user = await UserRepository(db).create(
                external_id="parity-audit-second-user",
                name=second_name,
                role="member",
                permissions=[],
            )
            await db.commit()
            second_id = second_user.id

        seeded_ids: set[str] = set()
        async with isolated_app.state.db_session_factory() as db:
            repo = AuditLogRepository(db)
            admin_entry = await repo.create(
                user_id=admin_id,
                actor_id=str(admin_id),
                actor_type="user",
                action="parity.sitewide.admin",
                resource_type="parity-audit-sitewide",
                resource_id=None,
                details={},
                ip_address=None,
            )
            seeded_ids.add(str(admin_entry.id))
            second_entry = await repo.create(
                user_id=second_id,
                actor_id=str(second_id),
                actor_type="user",
                action="parity.sitewide.second",
                resource_type="parity-audit-sitewide",
                resource_id=None,
                details={},
                ip_address=None,
            )
            seeded_ids.add(str(second_entry.id))

        # A user-less row admits no tenant-scoped policy — the writer
        # must run under the RLS bypass (see AuditLogRepository.create).
        async with isolated_app.state.db_session_factory() as db:
            repo = AuditLogRepository(db)
            async with rls_bypass(db):
                null_entry = await repo.create(
                    user_id=None,
                    actor_id="parity-null-actor",
                    actor_type="system",
                    action="parity.sitewide.null",
                    resource_type="parity-audit-sitewide",
                    resource_id=None,
                    details={},
                    ip_address=None,
                )
            seeded_ids.add(str(null_entry.id))

        base = "/v1/admin/audit-logs"
        filt = {"resource_type": "parity-audit-sitewide", "limit": 50}
        listed = await isolated_admin_client.get(base, params=filt)
        assert listed.status_code == 200, listed.text
        body = listed.json()
        # (a) Count parity: rows from all three owners, full seeded count.
        assert body["total"] == 3
        assert len(body["items"]) == 3
        assert {i["id"] for i in body["items"]} == seeded_ids
        assert {i["action"] for i in body["items"]} == {
            "parity.sitewide.admin",
            "parity.sitewide.second",
            "parity.sitewide.null",
        }

        # (b) Actions parity: second-user-only and NULL-only actions appear.
        actions = await isolated_admin_client.get(f"{base}/actions")
        assert actions.status_code == 200, actions.text
        assert "parity.sitewide.second" in actions.json()
        assert "parity.sitewide.null" in actions.json()

        # (c) Second user's actor name resolves over HTTP (no sliced-ID).
        second_item = next(
            i for i in body["items"] if i["action"] == "parity.sitewide.second"
        )
        assert second_item["actor_display_name"] == second_name
        assert second_item["actor_display_name"] != str(second_id)[:8]

    @pytest.mark.asyncio
    async def test_status_code_class_filters(
        self,
        isolated_app: Any,
        isolated_admin_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Single-digit status_code filters by class; full codes stay exact."""
        from core.rbac import invalidate_permissions
        from repositories.audit_log_repository import AuditLogRepository
        from repositories.auth_repository import AuthRepository

        admin_id = isolated_org_and_key["user_id"]
        async with isolated_app.state.db_session_factory() as db:
            user = await AuthRepository(db).get_user_by_id(admin_id)
            assert user is not None
            user.permissions = sorted(set(user.permissions or []) | {"platform:manage"})
            await db.commit()
        await invalidate_permissions(isolated_app.state.redis, admin_id)

        async with isolated_app.state.db_session_factory() as db:
            repo = AuditLogRepository(db)
            for code in (200, 201, 404, 500):
                await repo.create(
                    user_id=admin_id,
                    actor_id=str(admin_id),
                    actor_type="user",
                    action=f"parity.status.{code}",
                    resource_type="parity-status-class",
                    resource_id=None,
                    details={"status_code": code},
                    ip_address=None,
                )

        base = "/v1/admin/audit-logs"
        cases = (
            (2, {200, 201}),
            (200, {200}),
            (4, {404}),
            (5, {500}),
        )
        for status_code, expected_codes in cases:
            resp = await isolated_admin_client.get(
                base,
                params={
                    "resource_type": "parity-status-class",
                    "status_code": status_code,
                    "limit": 50,
                },
            )
            assert resp.status_code == 200, (status_code, resp.text)
            body = resp.json()
            assert body["total"] == len(expected_codes), status_code
            assert len(body["items"]) == len(expected_codes), status_code
            assert {i["status_code"] for i in body["items"]} == expected_codes
            if status_code == 2:
                assert all(
                    200 <= i["status_code"] < 300 for i in body["items"]
                )

    @pytest.mark.asyncio
    async def test_status_code_malformed_cast_fails_loudly(
        self,
        isolated_app: Any,
        isolated_admin_client: AsyncClient,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """A malformed stored status_code fails the CAST listing loudly.

        Pinned current behavior (observed by running it): PostgreSQL
        rejects the CAST of ``"not-a-number"`` and SQLAlchemy's
        ``DBAPIError`` propagates unhandled through the ASGI test
        client (the app logs a 500 before re-raising) — never a silent
        skip or an empty result.
        """
        from core.rbac import invalidate_permissions
        from repositories.audit_log_repository import AuditLogRepository
        from repositories.auth_repository import AuthRepository
        from sqlalchemy.exc import DBAPIError

        admin_id = isolated_org_and_key["user_id"]
        async with isolated_app.state.db_session_factory() as db:
            user = await AuthRepository(db).get_user_by_id(admin_id)
            assert user is not None
            user.permissions = sorted(set(user.permissions or []) | {"platform:manage"})
            await db.commit()
        await invalidate_permissions(isolated_app.state.redis, admin_id)

        async with isolated_app.state.db_session_factory() as db:
            repo = AuditLogRepository(db)
            await repo.create(
                user_id=admin_id,
                actor_id=str(admin_id),
                actor_type="user",
                action="parity.status.malformed",
                resource_type="parity-status-malformed",
                resource_id=None,
                details={"status_code": "not-a-number"},
                ip_address=None,
            )

        with pytest.raises(
            DBAPIError, match='invalid input syntax for type integer: "not-a-number"'
        ):
            await isolated_admin_client.get(
                "/v1/admin/audit-logs",
                params={
                    "resource_type": "parity-status-malformed",
                    "status_code": 2,
                    "limit": 50,
                },
            )


# ═══════════════════════════════════════════════════════════════════════════
# API keys — default created_at/desc, no pagination
# ═══════════════════════════════════════════════════════════════════════════


class TestApiKeysParity:
    """Parity for ``GET /v1/projects/{pid}/api-keys`` (JWT, owner-gated)."""

    _NAMES = ("pk-parity-bravo", "pk-parity-alpha", "pk-parity-charlie")

    @pytest.mark.asyncio
    async def test_list_sort_contract(
        self,
        isolated_app: Any,
        isolated_project_id: UUID,
        isolated_org_and_key: dict[str, Any],
    ) -> None:
        """Default desc; name asc/desc flips; bogus → 422."""
        async with _jwt_client(isolated_app, isolated_org_and_key["jwt"]) as jwt_cli:
            for name in self._NAMES:
                r = await jwt_cli.post(
                    f"/v1/projects/{isolated_project_id}/api-keys",
                    json={"name": name, "permissions": ["project:read"]},
                )
                assert r.status_code == 201, r.text

            base = f"/v1/projects/{isolated_project_id}/api-keys"
            default = await jwt_cli.get(base)
            assert default.status_code == 200, default.text
            seeded = [
                k["name"] for k in default.json()["data"] if k["name"] in self._NAMES
            ]
            assert seeded == list(reversed(self._NAMES))

            asc = await jwt_cli.get(base, params={"sort_by": "name", "sort_dir": "asc"})
            desc = await jwt_cli.get(
                base, params={"sort_by": "name", "sort_dir": "desc"}
            )
            assert asc.status_code == 200 and desc.status_code == 200
            asc_seeded = [
                k["name"] for k in asc.json()["data"] if k["name"] in self._NAMES
            ]
            desc_seeded = [
                k["name"] for k in desc.json()["data"] if k["name"] in self._NAMES
            ]
            assert asc_seeded == sorted(self._NAMES)
            assert desc_seeded == sorted(self._NAMES, reverse=True)

            bad = await jwt_cli.get(base, params={"sort_by": "bogus"})
            assert bad.status_code == 422
