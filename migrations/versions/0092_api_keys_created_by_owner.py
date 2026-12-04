"""Drop ``api_keys.user_id`` — ``created_by`` becomes the single owner column.

``created_by`` is promoted from optional attribution to the sole owner:
``NOT NULL``, ``ON DELETE CASCADE`` to ``users(id)``, and the
``user_isolation`` RLS policy is rewritten to key on it.  ``user_id`` and
its FK are dropped; the model, repository, service, router, and auth
middleware follow.

Revision ID: 0092
Revises: 0091

Rollback note: structural rollback only — the downgrade restores the
``user_id`` column, its FK, the ``SET NULL`` ``created_by`` FK, and the
original ``user_id``-keyed policy, backfilling ``user_id`` from
``created_by``.  Ownership that predates the upgrade is not recoverable.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0092"
down_revision: str | None = "0091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWNER_EXPR = (
    "(current_setting('app.bypass_rls', true) = 'true') OR "
    "(created_by = NULLIF(current_setting('app.user_id', true), '')::uuid)"
)
"""The new owner expression — RLS bypass OR the row's ``created_by``."""

_USER_EXPR = (
    "(current_setting('app.bypass_rls', true) = 'true') OR "
    "(user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)"
)
"""The pre-0092 owner expression — RLS bypass OR the row's ``user_id``."""


def upgrade() -> None:
    """Promote ``created_by`` to the owner column and drop ``user_id``."""
    # note: ``true`` (transaction-local), not house ``false`` (0069:97, 0050:71):
    # a session-local flag leaks onto a reused connection; FORCE RLS filters rows.
    op.execute("SELECT set_config('app.bypass_rls','true',true)")

    # ── 1. Backfill the new owner from the column it replaces ──────────
    op.execute("UPDATE api_keys SET created_by = user_id WHERE created_by IS NULL")

    # ── 2. PG cannot ALTER the delete action in place: drop and re-add ──
    # Must precede the NOT NULL: SET NULL + NOT NULL would abort a user
    # deletion.
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT api_keys_created_by_fkey;")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_created_by_fkey "
        "FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE;"
    )

    # ── 3. The owner column is mandatory from here on ──────────────────
    op.execute("ALTER TABLE api_keys ALTER COLUMN created_by SET NOT NULL;")
    op.execute(
        "COMMENT ON COLUMN api_keys.created_by IS "
        "'Owning user — RLS owner, tenant scope, and API-key request identity.';"
    )

    # ── 4. Rewrite the policy BEFORE dropping user_id ───────────────────
    # Dropping the column auto-drops the dependent policy, which would
    # leave a deny-all window.
    op.execute("DROP POLICY IF EXISTS user_isolation ON api_keys;")
    op.execute(
        f"CREATE POLICY user_isolation ON api_keys USING ({_OWNER_EXPR}) "
        f"WITH CHECK ({_OWNER_EXPR});"
    )
    op.execute("ALTER TABLE api_keys FORCE ROW LEVEL SECURITY;")

    # ── 5. Drop the superseded owner column (its index goes with it) ───
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT api_keys_user_id_fkey;")
    op.execute("ALTER TABLE api_keys DROP COLUMN user_id;")


def downgrade() -> None:
    """Restore ``user_id`` as the owner column — structural rollback only."""
    op.execute("SELECT set_config('app.bypass_rls','true',true)")

    # ── 1. Re-add the old owner column and backfill it ─────────────────
    op.execute("ALTER TABLE api_keys ADD COLUMN user_id UUID;")
    op.execute("UPDATE api_keys SET user_id = created_by;")
    op.execute("ALTER TABLE api_keys ALTER COLUMN user_id SET NOT NULL;")

    # ── 2. Re-add the old owner FK (CASCADE) ───────────────────────────
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_user_id_fkey "
        "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;"
    )

    # ── 3. Restore ``created_by`` as optional attribution (SET NULL) ───
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT api_keys_created_by_fkey;")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_created_by_fkey "
        "FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL;"
    )
    op.execute("ALTER TABLE api_keys ALTER COLUMN created_by DROP NOT NULL;")
    op.execute(
        "COMMENT ON COLUMN api_keys.created_by IS "
        "'The user who created this API key — used for attribution in "
        "API-key-authenticated requests.';"
    )

    # ── 4. Restore the original user_id-keyed policy ───────────────────
    op.execute("DROP POLICY IF EXISTS user_isolation ON api_keys;")
    op.execute(
        f"CREATE POLICY user_isolation ON api_keys USING ({_USER_EXPR}) "
        f"WITH CHECK ({_USER_EXPR});"
    )
    op.execute("ALTER TABLE api_keys FORCE ROW LEVEL SECURITY;")
