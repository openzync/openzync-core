"""Integration test for migration 0096 — remove the Cohere reranker backend.

Runs against a REAL PostgreSQL (testcontainers, same infra as
``test_migration_0082.py``).  Applies the chain up to 0095, seeds
pre-0096 ``users.config_override`` rows in every shape the upgrade
UPDATE branches on, applies 0096, and asserts the scrub contract:

- ``reranker_backend="cohere"`` + ``cohere_api_key`` → backend JSON null,
  key gone, unrelated keys (``llm_model``) preserved;
- ``reranker_backend="sentence_transformers"`` + stray ``cohere_api_key``
  → backend untouched, key gone, ``reranker_model`` preserved;
- ``cohere_api_key`` with no backend key → key gone, NO ``reranker_backend``
  key added, ``llm_model`` preserved;
- ``reranker_backend="cohere"`` without a key → backend null;
- empty ``config_override`` row → untouched.

Note: a SQL-NULL ``config_override`` row is unrepresentable at 0095 —
the column is NOT NULL (default ``'{}'``) — so the empty-object row
exercises the same untouched branch (no artefact keys → WHERE misses).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from tests.conftest import (
    _ensure_testcontainers_env,
    _start_postgres_container,
    sync_database_url,
)

pytestmark = pytest.mark.integration


def _run_alembic(sync_engine: Any, revision: str) -> None:
    """Run ``alembic upgrade <revision>`` against the sync engine."""
    from alembic.command import upgrade as alembic_upgrade
    from alembic.config import Config as AlembicConfig

    alembic_cfg = AlembicConfig("alembic.ini")
    with sync_engine.connect() as conn:
        alembic_cfg.attributes["connection"] = conn
        alembic_upgrade(alembic_cfg, revision)


@pytest.fixture(scope="module")
def pg() -> Any:
    """A module-scoped testcontainers PostgreSQL, torn down at module end."""
    _ensure_testcontainers_env()
    container = _start_postgres_container()
    yield container
    container.stop()


@pytest.fixture(scope="module")
def sync_engine(pg: Any) -> Any:
    """A sync engine to the testcontainers PG (Alembic runs synchronously)."""
    url = sync_database_url(pg.get_connection_url())
    engine = create_engine(url, pool_pre_ping=True)
    yield engine
    engine.dispose()


# Row ids ...030–...034, one per config_override shape.
ROW_IDS = {
    "cohere_with_key": "00000000-0000-0000-0000-000000000030",
    "sentence_transformers_with_stray_key": ("00000000-0000-0000-0000-000000000031"),
    "key_without_backend": "00000000-0000-0000-0000-000000000032",
    "cohere_without_key": "00000000-0000-0000-0000-000000000033",
    "empty_config": "00000000-0000-0000-0000-000000000034",
}

_SEED_CONFIGS: dict[str, dict[str, Any] | None] = {
    "cohere_with_key": {
        "reranker_backend": "cohere",
        "cohere_api_key": "test-cohere-secret",
        "llm_model": "x",
    },
    "sentence_transformers_with_stray_key": {
        "reranker_backend": "sentence_transformers",
        "cohere_api_key": "test-cohere-secret",
        "reranker_model": "m",
    },
    "key_without_backend": {
        "cohere_api_key": "test-cohere-secret",
        "llm_model": "x",
    },
    "cohere_without_key": {"reranker_backend": "cohere"},
    "empty_config": {},
}


def _seed_pre_0096_users(engine: Any) -> None:
    """Insert users whose ``config_override`` matches each 0096 branch."""
    with engine.connect() as conn:
        conn.execute(text("SELECT set_config('app.bypass_rls', 'true', false)"))
        conn.execute(
            text(
                "INSERT INTO organizations (id, name) VALUES "
                "('00000000-0000-0000-0000-000000000001', 'Acme')"
            )
        )
        for shape, config in _SEED_CONFIGS.items():
            conn.execute(
                text(
                    "INSERT INTO users "
                    "(id, external_id, role, permissions, config_override) "
                    "VALUES (:id, :external_id, 'member', '{}', "
                    "CAST(:config AS jsonb))"
                ),
                {
                    "id": ROW_IDS[shape],
                    "external_id": shape,
                    "config": json.dumps(config) if config is not None else None,
                },
            )
        conn.commit()


def _fetch_config(engine: Any, row_id: str) -> dict[str, Any] | None:
    """Read the raw ``config_override`` JSONB for a user row (None stays None)."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT config_override FROM users WHERE id = :id"),
            {"id": row_id},
        ).fetchone()
        return dict(row[0]) if row and row[0] is not None else None


class TestMigration0096:
    """Migration 0096 — Cohere backend/key scrubbed from ``config_override``."""

    def test_cohere_scrub_row_shapes(self, sync_engine: Any) -> None:
        """Apply 0095, seed, apply 0096, assert every branch of the UPDATE."""
        _run_alembic(sync_engine, "0095")
        _seed_pre_0096_users(sync_engine)
        _run_alembic(sync_engine, "0096")

        # (a) cohere backend + key: backend nulled, key gone, llm_model kept.
        cohere_cfg = _fetch_config(sync_engine, ROW_IDS["cohere_with_key"])
        assert cohere_cfg is not None
        assert "reranker_backend" in cohere_cfg
        assert cohere_cfg["reranker_backend"] is None
        assert "cohere_api_key" not in cohere_cfg
        assert cohere_cfg["llm_model"] == "x"

        # (b) sentence_transformers + stray key: backend/model kept, key gone.
        st_cfg = _fetch_config(
            sync_engine, ROW_IDS["sentence_transformers_with_stray_key"]
        )
        assert st_cfg is not None
        assert st_cfg["reranker_backend"] == "sentence_transformers"
        assert "cohere_api_key" not in st_cfg
        assert st_cfg["reranker_model"] == "m"

        # (c) key, no backend key: key gone, no reranker_backend key added.
        no_backend_cfg = _fetch_config(sync_engine, ROW_IDS["key_without_backend"])
        assert no_backend_cfg is not None
        assert "cohere_api_key" not in no_backend_cfg
        assert "reranker_backend" not in no_backend_cfg
        assert no_backend_cfg["llm_model"] == "x"

        # (d) cohere backend without key: nulled.
        cohere_only_cfg = _fetch_config(sync_engine, ROW_IDS["cohere_without_key"])
        assert cohere_only_cfg is not None
        assert cohere_only_cfg["reranker_backend"] is None

        # Empty config_override row untouched (no artefact keys).
        assert _fetch_config(sync_engine, ROW_IDS["empty_config"]) == {}
