"""Remove the ``approval`` registration mode.

BREAKING: ``registration_mode='approval'`` is no longer valid.  A stored
``'approval'`` value is reset to ``'invite_only'`` (the codebase default)
before the narrower check constraint is applied.  Signup returns a plain
``SignupResponse`` again — there is no pending-approval response.

Rollback note: the downgrade restores the old check constraint including
``'approval'``; rows stay as-is (a row reset to ``'invite_only'`` is not
restored to ``'approval'``).

Revision ID: 0094
Revises: 0093
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0094"
down_revision: str | None = "0093"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Reset stored ``approval`` rows, then narrow the check constraint."""
    op.execute(
        "UPDATE instance_settings SET registration_mode = 'invite_only' "
        "WHERE registration_mode = 'approval'"
    )
    op.drop_constraint(
        "ck_instance_settings_registration_mode", "instance_settings"
    )
    op.create_check_constraint(
        "ck_instance_settings_registration_mode",
        "instance_settings",
        sa.text("registration_mode IN ('open', 'invite_only')"),
    )


def downgrade() -> None:
    """Restore the old check constraint including ``approval``."""
    op.drop_constraint(
        "ck_instance_settings_registration_mode", "instance_settings"
    )
    op.create_check_constraint(
        "ck_instance_settings_registration_mode",
        "instance_settings",
        sa.text("registration_mode IN ('open', 'invite_only', 'approval')"),
    )
