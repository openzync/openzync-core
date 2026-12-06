"""Shared harness for worker integration tests (real DB, stubbed LLM/embed).

Every worker test runs against real Postgres + Redis + FalkorDB via
testcontainers (no new containers — the session ``engine``,
``redis_client`` and ``falkordb_url`` fixtures).  Only the two hermetic
seams are stubbed:

- the LLM backend (``core.llm.resolve_backend`` → fixed entity / fact /
  classification payloads, ``services.usage_service.make_sink`` → no-op);
- the embedder (``core.embeddings.embed_passage`` / ``embed_query`` →
  fixed 768-dim vector).

Import the fixtures explicitly (``conftest_workers.py`` is not
auto-loaded)::

    from tests.integration.conftest_workers import fake_arq_ctx  # noqa: F401
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from core.llm import ChatResponse, TokenUsage
from models.episode import Episode
from schemas.llm_outputs import CombinedLLMOutput

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

FAKE_VECTOR: list[float] = [0.1] * 768
"""Fixed embedder output — matches ``CANONICAL_EMBED_DIM``."""


def canned_llm_payload(
    *,
    fact_object: str = "Tea",
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One fixed LLM output: 1 classification + 1 entity + 1 fact."""
    return {
        "classification": {
            "intent": "greeting",
            "emotion": "joy",
            "valence": "positive",
            "arousal": "low",
            "confidence": 0.9,
        },
        "entities": (
            entities
            if entities is not None
            else [{"name": "Alice", "type": "Person"}]
        ),
        "relationships": [],
        "facts": [
            {
                "subject": "Alice",
                "predicate": "likes",
                "object": fact_object,
                "confidence": 0.9,
            }
        ],
        "structured_extractions": {},
        "invalidations": [],
    }


class FakeLLMBackend:
    """Stub LLM backend — pops canned payloads, records calls."""

    def __init__(self, payloads: list[dict[str, Any]] | None = None) -> None:
        self.payloads: list[dict[str, Any]] = list(payloads or [])
        self.calls: int = 0
        self.raise_on_chat: BaseException | None = None

    async def chat(self, messages: list[dict], **kwargs: Any) -> ChatResponse:
        self.calls += 1
        if self.raise_on_chat is not None:
            raise self.raise_on_chat
        payload = (
            self.payloads.pop(0) if self.payloads else canned_llm_payload()
        )
        usage = TokenUsage(prompt_tokens=10, completion_tokens=10)
        return ChatResponse(
            content=json.dumps(payload),
            model="fake",
            usage=usage,
            validated_data=CombinedLLMOutput.model_validate(payload),
        )


@pytest.fixture
def fake_llm() -> Any:
    """Fake LLM backend + ``resolve_backend``/``make_sink`` patches applied.

    Yields the ``FakeLLMBackend`` — append to ``payloads`` for multi-call
    runs, or set ``raise_on_chat`` for the LLM-throws error path.
    """
    fake = FakeLLMBackend()
    llm = AsyncMock()
    llm.chat.side_effect = fake.chat
    with (
        patch("core.llm.resolve_backend", return_value=llm),
        patch("services.usage_service.make_sink", return_value=AsyncMock()),
    ):
        yield fake


@pytest.fixture
def fake_embed(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Stub the embedder to the fixed 768-dim vector (no model download)."""
    async def _fake(texts: list[str]) -> list[list[float]]:
        return [list(FAKE_VECTOR) for _ in texts]

    monkeypatch.setattr("core.embeddings.embed_query", _fake)
    monkeypatch.setattr("core.embeddings.embed_passage", _fake)
    return FAKE_VECTOR


@pytest_asyncio.fixture
async def fake_arq_ctx(
    isolated_app: Any, redis_client: Any, falkordb_url: str,
) -> Any:
    """ARQ worker context: real factory + Redis pool + Falkor dispatcher."""
    from core.graph_backend import init_dispatcher
    from falkordb.asyncio import FalkorDB
    from redis.asyncio import BlockingConnectionPool

    pool = BlockingConnectionPool.from_url(
        falkordb_url, max_connections=5, decode_responses=True
    )
    client = FalkorDB(connection_pool=pool)
    # note: the raw ArqRedis pool, not the ARQPool wrapper — workers call
    # plain-Redis ops (get/setex/zcard) and enqueue_job on ctx["redis"],
    # exactly like the real ARQ worker does.
    ctx = {
        "db_session_factory": isolated_app.state.db_session_factory,
        "redis": isolated_app.state.arq_pool.pool,
        "graph_backend_dispatcher": init_dispatcher(),
        "falkordb_client": client,
    }
    yield ctx
    await client.connection.aclose()


@pytest_asyncio.fixture
async def worker_ctx(
    isolated_app: Any, isolated_org_and_key: dict, fake_arq_ctx: Any,
) -> Any:
    """``fake_arq_ctx`` + a planted ollama LLM backend (no real LLM call).

    Workers fail closed with ``LLMConfigurationError`` when no backend is
    configured.  The seed writes ``users.config_override`` directly (same
    store the PATCH route writes) — no HTTP, so the rate limiter and
    audit middleware stay out of the path.  ``fake_llm`` stubs the chat.
    """
    from repositories.user_repository import UserRepository
    from services.worker.worker_settings import init_worker_settings

    init_worker_settings()
    factory = isolated_app.state.db_session_factory
    user_id = isolated_org_and_key["user_id"]
    async with factory() as db:
        repo = UserRepository(db)
        existing = await repo.get_config_override(user_id)
        await repo.set_config_override(
            user_id,
            {
                **existing,
                "llm_backend": "ollama",
                "llm_base_url": "http://localhost:11434",
            },
        )
        await db.commit()
    redis = getattr(isolated_app.state, "redis", None)
    if redis is not None:
        try:
            await redis.delete(f"platform_config:{user_id}")
        except Exception:  # noqa: BLE001 — fixture setup only (mirrors old fn)
            pass
    return fake_arq_ctx


async def seed_session_with_episodes(
    factory: Any,
    user_id: UUID,
    project_id: UUID,
    count: int = 1,
    content: str = "I love tea, especially oolong",
) -> tuple[UUID, list[UUID]]:
    """Create a session + ``count`` episodes; return ids (real DB rows)."""
    from repositories.episode_repository import EpisodeRepository
    from repositories.session_repository import SessionRepository

    async with factory() as db:
        session = await SessionRepository(db).create(
            user_id=user_id,
            project_id=project_id,
            created_by=user_id,
            external_id=f"worker-{uuid.uuid4().hex[:8]}",
        )
        await db.commit()
        session_id = session.id
    async with factory() as db:
        await EpisodeRepository(db).batch_create(
            project_id=project_id,
            session_id=session_id,
            user_id=user_id,
            messages=[
                {"role": "user", "content": content, "metadata": {}}
                for _ in range(count)
            ],
        )
        await db.commit()
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(Episode.id)
                    .where(
                        Episode.session_id == session_id,
                        Episode.is_deleted.is_(False),
                    )
                    .order_by(Episode.sequence_number)
                )
            )
            .scalars()
            .all()
        )
    return session_id, list(rows)


async def episode_row(factory: Any, episode_id: UUID) -> Episode:
    """Fetch a detached episode row for bit/embedding assertions."""
    from core.rls import rls_bypass

    async with factory() as db:
        async with rls_bypass(db):
            row = (
                await db.execute(
                    select(Episode).where(Episode.id == episode_id)
                )
            ).scalar_one()
            db.expunge(row)
            return row


async def count_facts(factory: Any, user_id: UUID) -> int:
    """Count live facts for a user (real DB)."""
    from core.rls import rls_bypass
    from models.fact import Fact

    async with factory() as db:
        async with rls_bypass(db):
            return await db.scalar(
                select(func.count(Fact.id)).where(Fact.user_id == user_id)
            ) or 0
