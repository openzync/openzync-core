"""Drop the Postgres graph tables — graph data lives in FalkorDB/SurrealDB.

BREAKING: drops ``graph_observations``, ``graph_relationships``,
``graph_episode_entities``, and ``graph_entities``.  The Postgres graph
backend was removed in v1.1.0; FalkorDB/SurrealDB are the sole writers
in the graph store, so these tables are empty on Falkor/Surreal
deployments.  Any legacy rows from an old Postgres-backend deployment
are destroyed by design.

Rollback note: the downgrade is a documented no-op — dropped legacy
rows cannot be reconstructed, so recreating empty tables would only
pretend to roll back.  Restoring requires a database backup taken
before this migration.

Revision ID: 0093
Revises: 0092
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0093"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop the Postgres graph tables, child-first."""
    op.drop_table("graph_observations")
    op.drop_table("graph_relationships")
    op.drop_table("graph_episode_entities")
    op.drop_table("graph_entities")


def downgrade() -> None:
    """No-op: dropped legacy graph rows are unrecoverable (see docstring)."""
