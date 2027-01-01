"""Remove the Ollama LLM chat backend from stored platform configs.

⚠️ BREAKING: ``"ollama"`` is no longer a valid ``llm_backend``.  Ollama
remains the sole embedding backend — only its LLM chat-provider role is
removed.  Stored ``users.config_override`` rows still selecting ``"ollama"``
for the chat backend would 422 against the tightened ``LlmBackend``
Literal, so migrate them to ``"openai_like"`` (Ollama's OpenAI-compatible
``/v1`` endpoint works via that backend):

* ``llm_backend = "openai_like"``;
* if ``llm_base_url`` is a non-empty string that does not already end with
  ``/v1``, append ``/v1``;
* rows with null/empty ``llm_base_url`` are left as-is (no URL invented) —
  ``validate_llm_config`` rejects them loudly at use time;
* ``llm_model`` is untouched.

Raw SQL equivalent (``cfg`` = ``users.config_override``)::

    SET config_override = CASE
        WHEN coalesce(cfg->>'llm_base_url', '') <> ''
             AND cfg->>'llm_base_url' NOT LIKE '%/v1'
        THEN jsonb_set(jsonb_set(cfg, '{llm_backend}', '"openai_like"'),
                       '{llm_base_url}',
                       to_jsonb(cfg->>'llm_base_url' || '/v1'))
        ELSE jsonb_set(cfg, '{llm_backend}', '"openai_like"')
        END
    WHERE cfg->>'llm_backend' = 'ollama'

Revision ID: 0097
Revises: 0096

Rollback note: downgrade is a no-op.  The mapping is lossy (an appended
``/v1`` suffix and the original ``"ollama"`` selection cannot be
distinguished from a pre-existing ``openai_like`` row), so reversing it
would corrupt untouched configs.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rewrite stored ``llm_backend="ollama"`` rows to ``openai_like``."""
    # RLS is FORCE + fail-closed (0059/0060): DML must bypass it, same
    # one-liner as 0044/0050/0053/0065/0073/0074/0075/0076/0077/0083/0084/0085/0089.
    # Session-local; dies with the connection.
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute(  # noqa: S608 — static migration SQL, bound params
        sa.text(
            "UPDATE users SET config_override = CASE "
            "WHEN coalesce(config_override->>'llm_base_url', '') <> '' "
            "AND config_override->>'llm_base_url' NOT LIKE '%/v1' "
            # to_jsonb is polymorphic (anyelement): an untyped bind param
            # resolves to "unknown" and the planner raises DatatypeMismatch.
            "THEN jsonb_set(jsonb_set(config_override, '{llm_backend}', "
            "to_jsonb(CAST(:to_backend AS text))), '{llm_base_url}', "
            "to_jsonb(config_override->>'llm_base_url' || '/v1')) "
            "ELSE jsonb_set(config_override, '{llm_backend}', "
            "to_jsonb(CAST(:to_backend AS text))) END "
            "WHERE config_override->>'llm_backend' = :from_backend"
        ).bindparams(from_backend="ollama", to_backend="openai_like")
    )


def downgrade() -> None:
    """No-op: the ollama → openai_like mapping is lossy (see docstring)."""
    pass
