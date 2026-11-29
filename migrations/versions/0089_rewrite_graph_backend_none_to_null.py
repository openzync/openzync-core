"""Rewrite stored graph_backend "none" string to JSON null (disabled).

The ``"none"`` graph backend string was removed:
``GraphBackendLiteral`` is now ``Literal["falkordb", "surrealdb"]`` and an
explicit JSON ``null`` (``None``) means disabled.  Stored rows carrying
``{"graph_backend": "none"}`` would 422 on read under the new ``Literal``,
so rewrite them to JSON null in place — same disabled semantics, new
representation:

* ``users.config_override`` (authoritative store, all rows)

Raw SQL equivalent (``cfg`` = ``users.config_override``)::

    SET config_override = jsonb_set(cfg, '{graph_backend}', 'null'::jsonb)
    WHERE cfg->>'graph_backend' = 'none'

Revision ID: 0089
Revises: 0088

Rollback note: downgrade restores ``"none"`` for rows whose
``graph_backend`` is JSON null (reverse-safe — preserves the disabled
semantics under the old code).  Rows explicitly nulled after this
migration downgrades are indistinguishable and also revert to ``"none"``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0089"
down_revision: str | None = "0088"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rewrite stored ``graph_backend = "none"`` to JSON null (disabled)."""
    # RLS is FORCE + fail-closed (0059/0060): DML must bypass it, same
    # one-liner as 0044/0050/0053/0065/0073/0074/0075/0076/0077/0083/0084/0085.
    # Session-local; dies with the connection.
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute(  # noqa: S608 — static migration SQL
        "UPDATE users SET config_override = "
        "jsonb_set(config_override, '{graph_backend}', 'null'::jsonb) "
        "WHERE config_override->>'graph_backend' = 'none'"
    )


def downgrade() -> None:
    """Restore ``"none"`` for JSON-null ``graph_backend`` rows (reverse-safe)."""
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute(  # noqa: S608 — static migration SQL
        "UPDATE users SET config_override = "
        "jsonb_set(config_override, '{graph_backend}', '\"none\"') "
        "WHERE (config_override ? 'graph_backend') "
        "AND (config_override->>'graph_backend' IS NULL)"
    )
