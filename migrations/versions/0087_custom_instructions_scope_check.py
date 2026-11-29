"""Fail-closed scope guard for custom_instructions.

Deletes out-of-band ``scope`` rows, then adds CHECK
``ck_custom_instructions_scope`` restricting scope to
``extraction`` / ``user_summary``.

Revision ID: 0087
Revises: 0086
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM custom_instructions "
        "WHERE scope NOT IN ('extraction', 'user_summary')"
    )
    op.create_check_constraint(
        "ck_custom_instructions_scope",
        "custom_instructions",
        text("scope IN ('extraction', 'user_summary')"),
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_custom_instructions_scope", "custom_instructions", type_="check"
    )
