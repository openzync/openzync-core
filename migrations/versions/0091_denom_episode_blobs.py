"""Denormalize episode_blobs — drop session/project/user/created_by columns.

# ⚠️ BREAKING: episode_blobs no longer carries session_id, project_id,
user_id, or created_by. Tenant isolation moves to an episode-scoped RLS
policy (join through episodes.user_id). Repositories and services no longer
accept/persist the dropped columns.

Revision ID: 0091
Revises: 0090

Rollback note: downgrade restores the columns, indexes, FKs, and the direct
user_id RLS policy, backfilling from episodes (created_by = episodes.user_id).
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0091"
down_revision: str | None = "0090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BYPASS = "(current_setting('app.bypass_rls', true) = 'true')"
_EPISODE_OWNER = (
    "episode_id IN ("
    "SELECT id FROM episodes "
    "WHERE user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)"
)
_USER_OWNER = "user_id = NULLIF(current_setting('app.user_id', true), '')::uuid"


def _using(expr: str) -> str:
    """OR the RLS bypass into a USING/WITH CHECK expression."""
    return f"({_BYPASS} OR {expr})"


def upgrade() -> None:
    """Drop denormalized columns and replace RLS with episode-scoped policy."""
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")

    op.execute("DROP POLICY IF EXISTS user_isolation ON episode_blobs")

    op.execute("DROP INDEX IF EXISTS ix_episode_blobs_session")
    op.execute("DROP INDEX IF EXISTS ix_episode_blobs_project")

    for col in ("session_id", "project_id", "user_id", "created_by"):
        # Best-effort guessed FK names; DROP COLUMN IF EXISTS below also
        # cascades any remaining FK on the column.
        op.execute(
            f"ALTER TABLE episode_blobs "
            f"DROP CONSTRAINT IF EXISTS episode_blobs_{col}_fkey"
        )
        op.execute(f"ALTER TABLE episode_blobs DROP COLUMN IF EXISTS {col}")

    op.execute("ALTER TABLE episode_blobs FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY user_isolation ON episode_blobs "
        f"USING {_using(_EPISODE_OWNER)} "
        f"WITH CHECK {_using(_EPISODE_OWNER)}"
    )


def downgrade() -> None:
    """Restore denormalized columns/indexes/FKs and direct user_id RLS policy."""
    op.execute("SELECT set_config('app.bypass_rls', 'true', false)")
    op.execute("DROP POLICY IF EXISTS user_isolation ON episode_blobs")

    op.execute("ALTER TABLE episode_blobs ADD COLUMN session_id UUID")
    op.execute("ALTER TABLE episode_blobs ADD COLUMN project_id UUID")
    op.execute("ALTER TABLE episode_blobs ADD COLUMN user_id UUID")
    op.execute("ALTER TABLE episode_blobs ADD COLUMN created_by UUID")

    # Backfill from episodes; created_by = episodes.user_id per task spec.
    op.execute(
        """
        UPDATE episode_blobs AS b
        SET session_id = e.session_id,
            project_id = e.project_id,
            user_id = e.user_id,
            created_by = e.user_id
        FROM episodes AS e
        WHERE b.episode_id = e.id
        """
    )

    op.execute("ALTER TABLE episode_blobs ALTER COLUMN session_id SET NOT NULL")
    op.execute("ALTER TABLE episode_blobs ALTER COLUMN project_id SET NOT NULL")
    op.execute("ALTER TABLE episode_blobs ALTER COLUMN user_id SET NOT NULL")
    op.execute("ALTER TABLE episode_blobs ALTER COLUMN created_by SET NOT NULL")

    op.execute(
        "ALTER TABLE episode_blobs ADD CONSTRAINT episode_blobs_session_id_fkey "
        "FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE"
    )
    op.execute(
        "ALTER TABLE episode_blobs ADD CONSTRAINT episode_blobs_project_id_fkey "
        "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"
    )
    op.execute(
        "ALTER TABLE episode_blobs ADD CONSTRAINT episode_blobs_user_id_fkey "
        "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
    )
    op.execute(
        "ALTER TABLE episode_blobs ADD CONSTRAINT episode_blobs_created_by_fkey "
        "FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE"
    )

    op.create_index("ix_episode_blobs_session", "episode_blobs", ["session_id"])
    op.create_index("ix_episode_blobs_project", "episode_blobs", ["project_id"])

    op.execute("ALTER TABLE episode_blobs FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY user_isolation ON episode_blobs "
        f"USING {_using(_USER_OWNER)} "
        f"WITH CHECK {_using(_USER_OWNER)}"
    )
