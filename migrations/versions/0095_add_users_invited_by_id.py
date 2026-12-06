"""Add ``users.invited_by_id`` — who invited a user.

Nullable self-FK to ``users(id)`` with ``ON DELETE SET NULL``, indexed.
Set only by the invite flow (``InviteService.invite_user``); ``NULL``
means self-registered / root / pre-existing / admin-CRUD-created.  No
backfill — existing rows stay ``NULL``.

Raw SQL:
    ALTER TABLE users ADD COLUMN invited_by_id UUID;
    ALTER TABLE users ADD CONSTRAINT users_invited_by_id_fkey
        FOREIGN KEY (invited_by_id) REFERENCES users(id) ON DELETE SET NULL;
    CREATE INDEX ix_users_invited_by_id ON users (invited_by_id);

Rollback note: the downgrade drops the index, FK, and column — invite
attribution recorded since the upgrade is lost, nothing else changes.

Revision ID: 0095
Revises: 0094
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0095"
down_revision: str | None = "0094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable ``invited_by_id`` self-FK, its index, no backfill."""
    op.add_column(
        "users",
        sa.Column(
            "invited_by_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "User who invited this user (invite flow only).  NULL for "
                "self-registered, root, and pre-existing users; SET NULL "
                "when the inviter is hard-deleted."
            ),
        ),
    )
    op.create_foreign_key(
        "users_invited_by_id_fkey",
        "users",
        "users",
        ["invited_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_users_invited_by_id",
        "users",
        ["invited_by_id"],
    )


def downgrade() -> None:
    """Drop the index, FK, and column."""
    op.drop_index("ix_users_invited_by_id", table_name="users")
    op.drop_constraint("users_invited_by_id_fkey", "users", type_="foreignkey")
    op.drop_column("users", "invited_by_id")
