"""Harden users: verified flag hybrid + permissions subset CHECK.

Strips unknown permission grants fail-closed, drops the redundant
``is_email_verified`` column (derived from ``email_verified_at`` via a
hybrid_property), and adds ``ck_users_permissions_subset`` restricting
``permissions`` to the 8-string vocabulary shared with
``core.rbac.ALL_PERMISSIONS``.  ``ck_users_role`` already exists
(0043/0080) and is left untouched.

Raw SQL equivalent::

    UPDATE users SET permissions = (
        SELECT COALESCE(array_agg(p ORDER BY p), '{}')
        FROM unnest(permissions) AS p
        WHERE p = ANY (ARRAY['project:read',...])
    );
    ALTER TABLE users DROP COLUMN is_email_verified;
    ALTER TABLE users ADD CONSTRAINT ck_users_permissions_subset
        CHECK (permissions <@ ARRAY[...]::varchar[]);

Revision ID: 0088
Revises: 0087

Rollback note: the downgrade re-adds ``is_email_verified`` and backfills
``is_email_verified = (email_verified_at IS NOT NULL)``; stripped unknown
grants are NOT restored (fail-closed strip is lossy).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision: str = "0088"
down_revision: str | None = "0087"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSIONS_SUBSET = (
    "permissions <@ ARRAY['project:read','project:write','project:manage',"
    "'configuration:read','configuration:write','members:read',"
    "'members:write','platform:manage']::varchar[]"
)
_VOCAB_LITERAL = (
    "ARRAY['project:read','project:write','project:manage',"
    "'configuration:read','configuration:write','members:read',"
    "'members:write','platform:manage']"
)


def upgrade() -> None:
    op.execute(
        "UPDATE users SET permissions = ("  # noqa: S608 — static migration SQL
        "SELECT COALESCE(array_agg(p ORDER BY p), '{}') "
        "FROM unnest(permissions) AS p "
        f"WHERE p = ANY ({_VOCAB_LITERAL}))"
    )
    op.drop_column("users", "is_email_verified")
    op.create_check_constraint(
        "ck_users_permissions_subset",
        "users",
        text(_PERMISSIONS_SUBSET),
    )


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_email_verified",
            sa.Boolean(),
            server_default="false",
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE users SET is_email_verified = "  # noqa: S608 — static migration SQL
        "(email_verified_at IS NOT NULL)"
    )
    op.drop_constraint(
        "ck_users_permissions_subset", "users", type_="check"
    )
