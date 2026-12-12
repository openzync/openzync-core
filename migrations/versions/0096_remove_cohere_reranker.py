"""Remove the Cohere reranker backend from stored platform configs.

⚠️ BREAKING: the ``"cohere"`` reranker backend is removed entirely.
``reranker_backend`` now only accepts ``"sentence_transformers"`` (or JSON
null to disable) under ``RerankerBackend``, and the ``cohere_api_key``
field no longer exists.  Stored rows carrying either would fail validation
on read (unknown ``cohere_api_key`` is ignored under ``extra="ignore"`` on
``PlatformConfigBase``, but ``reranker_backend = "cohere"`` would 422
against the tightened Literal), so scrub them in place:

* ``users.config_override`` (authoritative store, all rows) — when
  ``reranker_backend`` holds ``"cohere"``, drop the ``cohere_api_key``
  key and rewrite ``reranker_backend`` to JSON null (disabled);
  otherwise (a stray ``cohere_api_key`` on a ``sentence_transformers``
  row, or a key with no backend key) just drop ``cohere_api_key`` and
  preserve the rest — the backend value is untouched and no spurious
  null is added.  The single UPDATE applies only to rows that carry
  either artefact; rows with neither are untouched.

Raw SQL equivalent (``cfg`` = ``users.config_override``)::

    SET config_override = CASE
        WHEN cfg->>'reranker_backend' = 'cohere' THEN
            jsonb_set(cfg - 'cohere_api_key',
                      '{reranker_backend}', 'null'::jsonb)
        ELSE cfg - 'cohere_api_key'
        END
    WHERE cfg IS NOT NULL
      AND (cfg ? 'cohere_api_key' OR cfg->>'reranker_backend' = 'cohere')

Revision ID: 0096
Revises: 0095

Rollback note: downgrade is a no-op.  Deleted ``cohere_api_key`` secrets
are unrecoverable, and the ``"cohere"`` backend string is intentionally
not restored — under the old code a nulled ``reranker_backend`` simply
disables re-ranking, so pre-migration behaviour is approximated rather
than exactly reversed.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop ``cohere_api_key`` and null out ``reranker_backend="cohere"``."""
    # RLS is FORCE + fail-closed (0059/0060): DML must bypass it, same
    # one-liner as 0044/0050/0053/0065/0073/0074/0075/0076/0077/0083/0084/0085/0089.
    # Session-local; dies with the connection.
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute(  # noqa: S608 — static migration SQL
        "UPDATE users SET config_override = CASE "
        "WHEN config_override->>'reranker_backend' = 'cohere' "
        "THEN jsonb_set(config_override - 'cohere_api_key', "
        "'{reranker_backend}', 'null'::jsonb) "
        "ELSE config_override - 'cohere_api_key' END "
        "WHERE config_override IS NOT NULL AND "
        "(config_override ? 'cohere_api_key' OR "
        "config_override->>'reranker_backend' = 'cohere')"
    )


def downgrade() -> None:
    """No-op: deleted API keys are unrecoverable (see module docstring)."""
    # Deleted ``cohere_api_key`` values cannot be restored, and the
    # "cohere" backend string is intentionally not restored either —
    # the old code treats a null reranker_backend as disabled.
    pass
