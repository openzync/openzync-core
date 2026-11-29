"""Backfill full permission grants onto the platform root (data-only).

``create_platform_root`` used to seed ``permissions=["platform:manage"]``,
so rows created before the full-grant fix boot with a single grant and
fail permission-gated reads (members/configuration/project).  Migration
0082 only unions ``platform:manage`` (already present on these rows), so
it is a no-op for them — this migration unions the remaining vocabulary.

Idempotent: the ``NOT ... @>`` guard makes re-runs a no-op.  Follows the
0080/0082 ``op.execute`` raw-SQL style (no ORM in migrations).

Raw SQL equivalent::

    UPDATE users
    SET permissions = (
        SELECT array_agg(DISTINCT p ORDER BY p)
        FROM unnest(COALESCE(users.permissions, '{}')
                || ARRAY[...]::character varying[]) AS p
    )
    WHERE external_id = 'root'
      AND NOT (COALESCE(permissions, '{}') @> ARRAY[...]::character varying[]);

Revision ID: 0090
Revises: 0089

Rollback note: downgrade is a deliberate no-op — removing grants on
rollback could lock the root out of the permission-gated reads the
grants enable.  Revoke explicitly per-user if needed.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0090"
down_revision: str | None = "0089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FULL_PERMISSIONS_LITERAL = (
    "ARRAY['configuration:read','configuration:write','members:read',"
    "'members:write','platform:manage','project:manage',"
    "'project:read','project:write']::character varying[]"
)
"""Full vocabulary as a Postgres array expression (sorted, canonical order)."""


def upgrade() -> None:
    """Union the full vocabulary into the root row's permission array."""
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("users")}
    if "permissions" not in cols:
        return
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute(
        "UPDATE users SET permissions = ("  # noqa: S608 — static migration SQL
        "SELECT array_agg(DISTINCT p ORDER BY p) "
        "FROM unnest(COALESCE(users.permissions, '{}') "
        f"|| {_FULL_PERMISSIONS_LITERAL}) AS p) "
        "WHERE external_id = 'root' "
        "AND NOT (COALESCE(permissions, '{}') "
        f"@> {_FULL_PERMISSIONS_LITERAL})"
    )


def downgrade() -> None:
    """No-op (see rollback note above)."""
