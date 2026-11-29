"""Drop custom_instructions.target_id — key becomes (user_id, scope, name).

After migration 0069 swapped ``organization_id`` → ``user_id`` (and dropped
the org-era indexes), ``target_id`` is dead weight: the ``user_summary``
scope already keys off ``user_id`` and ``extraction`` is platform-level per
user.  The unique key collapses to ``(user_id, scope, name)``.

Upgrade:
1. Dedupe earliest-wins per ``(user_id, scope, name)`` so the new unique
   index builds cleanly on databases with out-of-band rows.
2. Drop the legacy org-era indexes if still present, drop ``target_id``.
3. Create unique index on ``(user_id, scope, name)`` + lookup index on
   ``(user_id, scope)``.

Revision ID: 0086
Revises: 0085
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    # Collapse duplicate names per (user_id, scope), keeping the earliest
    # row.  Deterministic: ORDER BY created_at, id.
    op.execute(
        """
        DELETE FROM custom_instructions
        WHERE id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY user_id, scope, name
                    ORDER BY created_at ASC NULLS LAST, id ASC
                ) AS rn
                FROM custom_instructions
            ) sub
            WHERE rn > 1
        )
        """
    )
    op.execute(
        "DROP INDEX IF EXISTS ix_custom_instructions_unique_scope_name"
    )
    op.execute("DROP INDEX IF EXISTS ix_custom_instructions_scope_target")
    op.execute("ALTER TABLE custom_instructions DROP COLUMN IF EXISTS target_id")
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ix_custom_instructions_unique_scope_name
        ON custom_instructions (user_id, scope, name)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_custom_instructions_scope_lookup
        ON custom_instructions (user_id, scope)
        """
    )


def downgrade() -> None:
    """Re-add nullable ``target_id`` and the legacy COALESCE unique index."""
    op.execute(
        "ALTER TABLE custom_instructions "
        "ADD COLUMN IF NOT EXISTS target_id UUID"
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ix_custom_instructions_unique_scope_name
        ON custom_instructions (
            user_id,
            scope,
            COALESCE(target_id, '00000000-0000-0000-0000-000000000000'),
            name
        )
        """
    )
    op.execute("DROP INDEX IF EXISTS ix_custom_instructions_scope_lookup")
