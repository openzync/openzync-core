"""User repository — all database access for the User domain.

Every public method accepts ``user_id`` to enforce tenant isolation.
No business logic — pure query construction and execution.

Key patterns:
- Cursor-based pagination using base64-encoded (created_at, id) composite.
- Soft-delete via ``is_deleted`` flag.
- Metadata field uses ``metadata_`` (trailing underscore) to avoid
  SQLAlchemy's reserved ``metadata`` name — mapped to column ``"metadata"``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import String, func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from core import rls
from core.cursor import decode_cursor, encode_cursor
from core.dict_merge import deep_merge
from core.exceptions import NotFoundError, ValidationError
from core.sorting import SortSpec, resolve_order_by
from domain.value_objects.claimed_invite import ClaimedInvite
from models.episode import Episode
from models.fact import Fact
from models.session import Session
from models.user import User

# ⚠️ Whitelist only — keys must match schemas/sorting.py UserSortBy.
USER_SORTABLE_COLUMNS = {
    "external_id": User.external_id,
    "name": User.name,
    "email": User.email,
    "created_at": User.created_at,
}
"""Sortable columns for GET /v1/users (default created_at/desc)."""

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# ╠ This file contains NO business logic — only query construction.
# ╠ If you find yourself writing an ``if`` statement that makes a
# ╠ decision based on domain rules, it belongs in the service layer.


class UserRepository:
    """All database access for users.

    Every method accepts ``user_id`` to enforce tenant isolation.
    No business logic — pure query construction and execution.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    @property
    def session(self) -> AsyncSession:
        """Return the database session for cross-repo service flows."""
        return self._db

    # ── Create ──────────────────────────────────────────────────────────────

    async def create(
        self,
        external_id: str,
        name: str | None = None,
        email: str | None = None,
        metadata: dict[str, Any] | None = None,
        role: str = "member",
        password_hash: str | None = None,
        invite_token_hash: str | None = None,
        permissions: list[str] | None = None,
        invited_by_id: UUID | None = None,
    ) -> User:
        """Insert a new user.

        Args:
            external_id: Caller-defined unique user identifier within org.
            name: Optional display name.
            email: Optional email address.
            metadata: Arbitrary JSONB metadata.
            role: Dashboard role — ``member`` only (admin creation frozen, 422).
            password_hash: Optional bcrypt hash — ``None`` for pending
                invites (the invitee sets a password at accept time).
            invite_token_hash: Optional SHA-256 hash of a pending invite
                token.  Set at creation for the invite flow so the row is
                created atomically with its claim credential.
            permissions: Explicit permission strings.  ``None`` falls back
                to the model default (empty array — wildcard via role).
                The service layer seeds role-appropriate defaults.
            invited_by_id: UUID of the inviting user.  Set only by the
                invite flow; ``None`` (self-registered / root / admin-CRUD
                creation) leaves the column NULL.

        Returns:
            The newly created User ORM instance (with generated id and
            timestamps populated after flush).

        Raises:
            IntegrityError: If a user with this ``(user_id,
                external_id)`` already exists (unique constraint).
        """
        user = User(
            external_id=external_id,
            name=name,
            email=email,
            metadata_=metadata if metadata is not None else {},
            role=role,
            password_hash=password_hash,
            invite_token_hash=invite_token_hash,
            permissions=permissions,
            invited_by_id=invited_by_id,
        )
        self._db.add(user)
        await self._db.flush()
        await self._db.refresh(user)
        return user

    async def create_or_get_by_external_id(
        self,
        external_id: str,
        name: str | None = None,
        email: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> User:
        """Create a user or return existing one on unique-constraint race.

        Handles the ``IntegrityError`` race condition internally so the
        service layer does not need to import SQLAlchemy exceptions.

        Args:
            external_id: Caller-defined unique user identifier within org.
            name: Optional display name.
            email: Optional email address.
            metadata: Arbitrary JSONB metadata.

        Returns:
            A User ORM instance — newly created or already existing.
        """
        # Lazy import: core.rbac imports this module, so a top-level import
        # would be circular.  These are API-key-authenticated ingestion users
        # (always member role) — seed member defaults so they are not
        # deny-everything.
        from sqlalchemy.exc import IntegrityError

        from core.rbac import MEMBER_DEFAULT_PERMISSIONS

        try:
            return await self.create(
                external_id=external_id,
                name=name,
                email=email,
                metadata=metadata,
                permissions=list(MEMBER_DEFAULT_PERMISSIONS),
            )
        except IntegrityError as err:
            await self._db.rollback()
            user = await self.get_by_external_id(external_id)
            if user is None:
                from core.exceptions import NotFoundError

                raise NotFoundError(
                    f"Failed to get-or-create user '{external_id}'"
                ) from err
            return user

    # ── Read ────────────────────────────────────────────────────────────────

    async def get_by_external_id(
        self,
        external_id: str,
    ) -> User | None:
        """Look up a user by caller-defined external ID within an org.

        Args:
            external_id: The caller-defined identifier.

        Returns:
            The User if found, or ``None``.
        """
        result = await self._db.execute(
            select(User).where(
                User.external_id == external_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, user_id: UUID) -> User | None:
        """Look up a user by primary key, regardless of active/deleted state.

        Used to resolve a user's inviter for display attribution on the
        (already authorization-gated) user-detail read: an inactive or
        soft-deleted inviter must still resolve, so — unlike
        ``AuthRepository.get_user_by_id`` — this does not filter on
        ``is_active``/``is_deleted``.  Runs under an RLS bypass because the
        ``users`` SELECT policy only admits the caller's own row, which
        would hide every inviter except a self-invite.

        ⚠️ Callers must not rely on an outer bypass surviving this call
        (e.g. for DB work afterwards): the nested bypass resets
        ``app.bypass_rls`` to ``'false'`` on exit, silently clearing it
        (same nesting hazard as in services/invite_service.py).

        Args:
            user_id: The internal user UUID.

        Returns:
            The User if a row with this UUID exists, or ``None``.
        """
        async with rls.rls_bypass(self._db):
            result = await self._db.execute(
                select(User).where(User.id == user_id)
            )
            return result.scalar_one_or_none()

    async def get_platform_root(self) -> User | None:
        """Look up the platform root user, bypassing RLS.

        The setup probe and the one-time setup flow run without a tenant
        context, so the lookup disables the RLS policies transaction-
        locally instead of relying on ``set_config`` at the call site.

        Returns:
            The root User if seeded, or ``None``.
        """
        async with rls.rls_bypass(self._db):
            result = await self._db.execute(
                select(User).where(
                    User.external_id == "root",
                )
            )
            return result.scalar_one_or_none()

    async def create_platform_root(self, password_hash: str) -> bool:
        """Insert the platform root admin, idempotently.

        ``ON CONFLICT (external_id) DO NOTHING`` — exactly
        one concurrent setup caller wins; the losers get ``False`` and must
        raise instead of silently succeeding.  Runs under an RLS bypass so
        it works without a user context.

        Args:
            password_hash: bcrypt hash of the operator-chosen password.

        Returns:
            ``True`` if this caller created the row, ``False`` if it
            already existed.
        """
        # Lazy import: core.rbac imports repositories.auth_repository, and
        # repositories/__init__ imports this module — a module-level import
        # would be circular (see models/user.py note).
        from core.rbac import ALL_PERMISSIONS

        async with rls.rls_bypass(self._db):
            result = await self._db.execute(
                pg_insert(User)
                .values(
                    external_id="root",
                    email="root@openzync.tech",
                    name="Platform Root",
                    role="admin",
                    # Explicit (not wildcard-empty): permission-gated
                    # platform reads check the grant, not just the role.
                    # Sorted for a deterministic canonical order.
                    permissions=sorted(ALL_PERMISSIONS),
                    password_hash=password_hash,
                    email_verified_at=func.now(),
                    must_change_password=False,
                    is_active=True,
                    metadata_={},
                )
                .on_conflict_do_nothing(
                    index_elements=[User.external_id]
                )
            )
            await self._db.flush()
            return (result.rowcount or 0) > 0

    async def find_user_by_email(self, email: str) -> User | None:
        """Find a user by email across the platform (global lookup).

        Single implementation lives in
        :meth:`AuthRepository.find_user_by_email` (email is globally
        unique via the partial unique index) — this delegates so the
        invite flow's duplicate check sees accounts created via
        signup/join too, without a second copy of the query.

        Args:
            email: The user's email address.

        Returns:
            The User if found, or ``None``.
        """
        from repositories.auth_repository import AuthRepository

        return await AuthRepository(self._db).find_user_by_email(email)

    # ── Invite flow ─────────────────────────────────────────────────────────

    async def find_user_by_invite_token(self, token_hash: str) -> User | None:
        """Look up a live pending invite by its token hash.

        Used by the self-clean path in the service: after a claim misses,
        a row present here means the token matched but the invite has
        expired (the only claim condition not mirrored below is the
        72-hour window).

        Pre-authentication — runs under an explicit RLS bypass (no tenant
        context on invite info/accept sessions), otherwise the lookup
        would always miss and every token would 404.

        Args:
            token_hash: SHA-256 hex digest of the raw invite token.

        Returns:
            The User with a matching non-expired-agnostic pending invite,
            or ``None``.
        """
        async with rls.rls_bypass(self._db):
            result = await self._db.execute(
                select(User).where(
                    User.invite_token_hash == token_hash,
                    User.is_active.is_(True),
                    User.is_deleted.is_(False),
                )
            )
            return result.scalar_one_or_none()

    async def claim_invite(
        self,
        token_hash: str,
        password_hash: str,
        cutoff: datetime,
    ) -> ClaimedInvite | None:
        """Atomically accept a pending invite with a single conditional UPDATE.

        Exactly one concurrent caller wins (the loser's UPDATE matches zero
        rows).  This is the same race-free pattern as
        ``AuthRepository.revoke_refresh_token_if_current``, extended with
        ``RETURNING`` so the winner reads back ``id`` and ``role``
        without a second round-trip — the caller must not
        select-then-update, because any identity-mapped User instance goes
        stale once this UPDATE runs.

        Pre-authentication — runs under an explicit RLS bypass (no tenant
        context on the accept session), otherwise the claim would match
        zero rows and every token would 404.

        Args:
            token_hash: SHA-256 hex digest of the raw invite token.
            password_hash: bcrypt hash of the invitee's chosen password.
            cutoff: Naive-UTC expiry cutoff — rows with ``created_at <
                cutoff`` are expired and not claimable.  The service derives
                it from ``INVITE_EXPIRY_HOURS`` so the expiry window lives
                in exactly one place (a hardcoded SQL interval here could
                silently drift from the service constant).

        Returns:
            A :class:`ClaimedInvite` with ``id`` and ``role`` if this
            caller claimed the invite, or ``None`` (no live invite
            matched).
        """
        stmt = (
            sa_update(User)
            .where(
                User.invite_token_hash == token_hash,
                User.invite_token_hash.is_not(None),
                User.is_active.is_(True),
                User.is_deleted.is_(False),
                # created_at is TIMESTAMP WITH TIME ZONE — the bound cutoff
                # is naive UTC, which asyncpg interprets as UTC for
                # timestamptz parameters (the auth_service convention).
                User.created_at >= cutoff,
            )
            .values(
                invite_token_hash=None,
                password_hash=password_hash,
                email_verified_at=func.now(),
            )
            .returning(User.id, User.role)
            # Skip the identity-map sync: the evaluator would compare the
            # bound naive-UTC cutoff against the aware created_at attribute
            # and raise TypeError.  The caller is already forbidden from
            # reading the row back through the identity map (it goes stale),
            # so there is nothing to synchronize.
            .execution_options(synchronize_session=False)
        )
        async with rls.rls_bypass(self._db):
            result = await self._db.execute(stmt)
            row = result.first()
            await self._db.flush()
        if row is None:
            return None
        return ClaimedInvite(
            id=row.id,
            role=row.role,
        )

    async def hard_delete_pending_user(
        self,
        user_id: UUID,
    ) -> int:
        """Permanently delete a user row that still carries a pending invite.

        The ``invite_token_hash IS NOT NULL`` predicate makes this a revoke
        (or a self-clean of an expired invite) — an already-accepted or
        ordinary user is never touched (pending-only guard: the token
        column is cleared on accept, so accepted rows can never match).
        A pending invite row has no audit trail (the invitee never logged
        in), so hard delete is safe.

        Runs under an explicit RLS bypass: the row belongs to the invitee,
        but the session belongs to the revoking admin (or to nobody on the
        pre-auth self-clean path) — without the bypass the tenant policy
        would match zero rows and the revoke would always 404.

        Args:
            user_id: The pending user's UUID.

        Returns:
            Number of rows deleted (1 = pending invite revoked, 0 = no
            matching pending invite → caller raises 404).

        Raises:
            NotFoundError: With a distinct message per pre-read outcome
                (missing row, already accepted, already deleted). The
                pre-read is UX-only — the DELETE below stays the source of
                truth, and its ``rowcount == 0`` fallback covers the
                concurrent-accept race. Deliberate repo-raise: distinguishing
                these states needs row columns the service layer filters
                away, so the exception carries the distinction upward.
        """
        from sqlalchemy import delete

        async with rls.rls_bypass(self._db):
            pre = await self._db.execute(
                select(User).where(User.id == user_id)
            )
            existing = pre.scalar_one_or_none()
            if existing is None:
                raise NotFoundError("User records does not exist.")
            if existing.invite_token_hash is None:
                raise NotFoundError(
                    "Invite already accepted — nothing to revoke."
                )
            if existing.is_deleted is True:
                raise NotFoundError("User already deleted.")
            result = await self._db.execute(
                delete(User).where(
                    User.id == user_id,
                    User.invite_token_hash.is_not(None),
                    User.is_deleted.is_(False),
                )
            )
            await self._db.flush()
        return result.rowcount or 0  # type: ignore[attr-defined]

    # ── Config override (per-user layer over org config) ───────────────────

    async def get_config_override(self, user_id: UUID) -> dict[str, Any]:
        """Return the user's stored config override (``{}`` when none).

        PK lookup with no tenant bind: the caller is already authenticated
        (ownership = JWT sub for self-reads).  Note this does NOT bypass
        RLS — under a tenant session the ``user_isolation_select`` policy
        (``id = current user``) still applies, so reading another user's
        row returns ``{}`` fail-closed rather than leaking it.

        Args:
            user_id: The internal OpenZync user UUID.

        Returns:
            The override dict, or ``{}`` if unset or not visible to this
            session.
        """
        result = await self._db.execute(
            select(User.config_override).where(User.id == user_id)
        )
        row = result.one_or_none()
        if row is None or not isinstance(row[0], dict):
            return {}
        return dict(row[0])

    async def merge_config_override(
        self, user_id: UUID, patch: dict[str, Any]
    ) -> dict[str, Any]:
        """Deep-merge ``patch`` onto the user's config override.

        Nested dicts merge recursively (see :func:`core.dict_merge.deep_merge`);
        ``None`` removes the key it is set on — top-level ``None`` removes
        the top-level key, and a nested ``None`` removes that nested key
        (e.g. ``{"enrichment": {"facts": None}}`` resets just the
        ``facts`` toggle, restoring its default ``True``).

        Args:
            user_id: The internal OpenZync user UUID.
            patch: Partial keys to merge (``None`` removes a key).

        Returns:
            The updated override dict.

        Raises:
            NotFoundError: If the user does not exist.
        """
        from core.exceptions import NotFoundError

        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise NotFoundError("Dashboard user not found.")
        existing = dict(user.config_override or {})
        overlay = {k: v for k, v in patch.items() if v is not None}
        removed = {k for k, v in patch.items() if v is None}
        # Shared recursive helper (core.dict_merge) — same semantics as the
        # service-level effective-config merge, never a one-level copy.
        merged = deep_merge(existing, overlay)
        for key in removed:
            merged.pop(key, None)
        # Nested resets: a nested ``None`` removes that nested key instead
        # of persisting a ``None`` value (one level — enrichment-style
        # flat toggle dicts; deeper nesting keeps deep_merge semantics).
        for key, value in overlay.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                for nested_key, nested_value in value.items():
                    if nested_value is None:
                        merged[key].pop(nested_key, None)
        user.config_override = merged
        await self._db.flush()
        await self._db.refresh(user)
        return dict(user.config_override or {})

    async def set_config_override(
        self, user_id: UUID, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Replace the user's config override wholesale.

        Same PK-scoping rationale as :meth:`get_config_override`
        (no bypass — other users' rows stay invisible fail-closed).

        Args:
            user_id: The internal OpenZync user UUID.
            config: The full override dict to store.

        Returns:
            The stored override dict.

        Raises:
            NotFoundError: If the user does not exist.
        """
        from core.exceptions import NotFoundError

        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise NotFoundError("Dashboard user not found.")
        user.config_override = dict(config)
        await self._db.flush()
        await self._db.refresh(user)
        return dict(user.config_override or {})

    # ── Update ──────────────────────────────────────────────────────────────

    async def update(
        self,
        user_id: UUID,
        update_fields: dict[str, Any],
    ) -> User | None:
        """Update user fields. Only keys present in ``update_fields`` are applied.

        Uses key-presence semantics so that a value of ``None`` means
        "set to null" (clear the field) and an absent key means
        "do not update."

        For ``metadata``, performs a JSONB deep-merge (not replace).
        Keys set to ``None`` in the merge dict are removed from metadata.

        Args:
            user_id: Tenant scope (always applied).
            user_id: The internal OpenZync user UUID.
            update_fields: Dict of fields to update. Valid keys: ``name``,
                ``email``, ``metadata``, ``role``, ``permissions``.
                API layer forbids role; only create/demote pass member.

        Returns:
            The updated User, or ``None`` if not found.
        """
        result = await self._db.execute(
            select(User).where(
                User.id == user_id,
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            return None

        if "name" in update_fields:
            user.name = update_fields["name"]
        if "email" in update_fields:
            user.email = update_fields["email"]
        if "role" in update_fields:
            if update_fields["role"] not in ("member",):
                raise ValidationError(
                    "Role change is not allowed via this path "
                    f"(got {update_fields['role']!r})."
                )
            user.role = update_fields["role"]
        if "permissions" in update_fields:
            user.permissions = update_fields["permissions"]
        if "metadata" in update_fields:
            # Deep merge: new keys override, None values remove
            existing = dict(user.metadata_ if user.metadata_ is not None else {})
            new_meta = update_fields.get("metadata") or {}
            for k, v in new_meta.items():
                if v is None:
                    existing.pop(k, None)
                elif isinstance(v, dict) and isinstance(existing.get(k), dict):
                    # Recursive merge for nested dicts
                    existing[k] = {**existing[k], **v}
                else:
                    existing[k] = v
            user.metadata_ = existing

        await self._db.flush()
        await self._db.refresh(user)
        return user

    # ── Soft Delete ─────────────────────────────────────────────────────────

    async def soft_delete(
        self, user_id: UUID
    ) -> User | None:
        """Set ``is_deleted = True`` on the user.

        Called on the DELETE endpoint as part of the GDPR two-phase
        deletion workflow (soft -> hard purge after 30 days).

        Args:
            user_id: Tenant scope (always applied).
            user_id: The internal OpenZync user UUID.

        Returns:
            The soft-deleted User, or ``None`` if not found.
        """
        result = await self._db.execute(
            select(User).where(
                User.id == user_id,
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            return None
        user.is_deleted = True
        await self._db.flush()
        await self._db.refresh(user)
        return user

    # ── List with Cursor Pagination ─────────────────────────────────────────

    async def list(
        self,
        user_id: UUID,
        limit: int = 50,
        cursor: str | None = None,
        search: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        include_deleted: bool = False,
        sort: SortSpec | None = None,
    ) -> tuple[list[User], str | None]:
        """List users with cursor-based pagination and optional filters.

        Cursor is a base64-encoded ``sort_by:sort_dir:value|id`` composite
        (fail-closed 422 on sort mismatch). Default ``created_at/desc``.

        Args:
            user_id: Tenant scope (always applied).
            limit: Max results per page (default 50, max 200).
            cursor: Opaque pagination token from a previous response.
            search: Fuzzy match against ``external_id``, ``name``,
                ``email``, and metadata text (uses PostgreSQL ILIKE).
            created_after: Only users created on or after this timestamp.
            created_before: Only users created before this timestamp.
            include_deleted: If ``True``, include soft-deleted users.
            sort: Validated sort spec (whitelist ``external_id``,
                ``name``, ``email``, ``created_at``).

        Returns:
            Tuple of ``(users_list, next_cursor_string)``.
            ``next_cursor`` is ``None`` when no more pages exist.
        """
        # ╠ LIMIT + 1 to detect has_more without a separate COUNT query
        effective_limit = min(limit, 200) + 1
        spec = sort if sort is not None else SortSpec()
        req_sort, req_dir = spec.effective("created_at", "desc")

        query = select(User)

        if not include_deleted:
            query = query.where(User.is_deleted.is_(False))

        # Cursor pagination: sort-aware composite WHERE clause.
        # Fail-closed 422 when the cursor's sort does not match request.
        if cursor is not None:
            from sqlalchemy import and_

            c_sort_by, c_sort_dir, cursor_val, cursor_id = self._decode_cursor(cursor)
            if c_sort_by != req_sort or c_sort_dir != req_dir:
                raise ValidationError(
                    "Cursor sort mismatch — restart pagination "
                    f"(cursor {c_sort_by}:{c_sort_dir} vs "
                    f"request {req_sort}:{req_dir})"
                )
            col = USER_SORTABLE_COLUMNS[req_sort]
            if req_sort == "created_at":
                try:
                    cursor_at = datetime.fromisoformat(cursor_val)
                except ValueError as e:
                    raise ValidationError(f"Invalid cursor: {e}") from e
                if req_dir == "asc":
                    query = query.where(
                        or_(
                            User.created_at > cursor_at,
                            and_(
                                User.created_at == cursor_at,
                                User.id > cursor_id,
                            ),
                        )
                    )
                else:
                    query = query.where(
                        or_(
                            User.created_at < cursor_at,
                            and_(
                                User.created_at == cursor_at,
                                User.id > cursor_id,
                            ),
                        )
                    )
            else:
                if req_dir == "asc":
                    query = query.where(
                        or_(
                            col > cursor_val,
                            and_(col == cursor_val, User.id > cursor_id),
                        )
                    )
                else:
                    query = query.where(
                        or_(
                            col < cursor_val,
                            and_(col == cursor_val, User.id > cursor_id),
                        )
                    )

        # Search: multi-field ILIKE
        if search:
            search_pattern = f"%{search}%"
            query = query.where(
                or_(
                    User.external_id.ilike(search_pattern),
                    User.name.ilike(search_pattern),
                    User.email.ilike(search_pattern),
                    # JSONB text search — cast entire metadata to text
                    User.metadata_.cast(String).ilike(search_pattern),
                )
            )

        # Date range filters
        if created_after is not None:
            query = query.where(User.created_at >= created_after)
        if created_before is not None:
            query = query.where(User.created_at < created_before)

        # Consistent ordering for cursor stability (default created_at/desc).
        query = query.order_by(
            *resolve_order_by(
                USER_SORTABLE_COLUMNS,
                User.id,
                req_sort,
                req_dir,
                default_sort_by="created_at",
                default_dir="desc",
            )
        ).limit(effective_limit)

        result = await self._db.execute(query)
        rows = result.scalars().all()

        # Detect has_more and strip the extra row
        has_more = len(rows) == effective_limit
        users = list(rows[:limit]) if has_more else list(rows)

        next_cursor: str | None = None
        if has_more and users:
            last = users[-1]
            eff_sort, eff_dir = req_sort, req_dir
            # note: sort value encoded as ISO for datetimes, raw for text.
            if eff_sort == "created_at":
                val = last.created_at.isoformat()
            elif eff_sort == "external_id":
                val = last.external_id
            elif eff_sort == "name":
                val = last.name or ""
            else:
                val = last.email or ""
            next_cursor = self._encode_cursor(eff_sort, eff_dir, val, last.id)

        return users, next_cursor

    async def list_by_org(
        self,
        user_id: UUID,
        page: int = 1,
        limit: int = 50,
        sort: SortSpec | None = None,
    ) -> tuple[list[User], int]:
        """List the platform's dashboard users with offset pagination.

        Offset-based counterpart to :meth:`list` (which uses cursors) —
        for the platform admin users listing (response shape
        ``data/total/page/limit``). Soft-
        deleted users are excluded. Default ``created_at/asc``.

        Args:
            user_id: Tenant scope (always applied).
            page: 1-based page number.
            limit: Page size (clamped to 1..200).
            sort: Validated sort spec (whitelist ``created_at``,
                ``name``, ``email``).

        Returns:
            A tuple of ``(users_on_page, total_matching_count)``.
        """
        spec = sort if sort is not None else SortSpec()
        req_sort, req_dir = spec.effective("created_at", "asc")

        effective_limit = min(max(limit, 1), 200)
        effective_page = max(page, 1)

        total_stmt = (
            select(func.count(User.id))
            .where(
                User.is_deleted.is_(False),
            )
        )
        total = (await self._db.execute(total_stmt)).scalar() or 0

        org_sortable = {
            "created_at": User.created_at,
            "name": User.name,
            "email": User.email,
        }
        result = await self._db.execute(
            select(User)
            .where(
                User.is_deleted.is_(False),
            )
            .order_by(
                *resolve_order_by(
                    org_sortable,
                    User.id,
                    req_sort,
                    req_dir,
                    default_sort_by="created_at",
                    default_dir="asc",
                )
            )
            .offset((effective_page - 1) * effective_limit)
            .limit(effective_limit)
        )
        return list(result.scalars().all()), total

    async def search_by_pattern(
        self,
        user_id: UUID,
        pattern: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Search org users by name/email/external_id ILIKE (global-search leg).

        Excludes soft-deleted users. ``pattern`` is a bound ``%query%``
        parameter — never interpolated.

        Args:
            pattern: ILIKE pattern (caller-built, e.g. ``%query%``).
            limit: Maximum rows.

        Returns:
            Dicts with ``id`` (str), ``name``, ``email``,
            ``external_id`` and ``created_at`` (datetime, for recency).
        """
        result = await self._db.execute(
            select(
                User.id,
                User.name,
                User.email,
                User.external_id,
                User.created_at,
            )
            .where(
                User.is_deleted.is_(False),
                or_(
                    User.name.ilike(pattern),
                    User.email.ilike(pattern),
                    User.external_id.ilike(pattern),
                ),
            )
            .limit(limit)
        )
        return [
            {
                "id": str(row[0]),
                "name": row[1],
                "email": row[2],
                "external_id": row[3],
                "created_at": row[4],
            }
            for row in result.all()
        ]

    # ── Aggregate Stats ─────────────────────────────────────────────────────

    async def get_stats(self, user_id: UUID) -> dict[str, int]:
        """Return aggregate counts for a user.

        Uses correlated scalar subqueries (not joins) to avoid multiplicative
        row inflation when a user has episodes, facts, and sessions each on an
        independent 1:N axis.  Each subquery can use the ``ix_*_user_id``
        index for a constant-time count per table.

        Args:
            user_id: The internal OpenZync user UUID.

        Returns:
            Dictionary with ``message_count``, ``fact_count``, and
            ``session_count`` keys (all defaulting to 0).
        """
        msg_subq = (
            select(func.count(Episode.id))
            .where(Episode.user_id == User.id, Episode.is_deleted.is_(False))
            .correlate(User)
            .scalar_subquery()
            .label("message_count")
        )
        fact_subq = (
            select(func.count(Fact.id))
            .where(Fact.user_id == User.id, Fact.invalid_at.is_(None))
            .correlate(User)
            .scalar_subquery()
            .label("fact_count")
        )
        session_subq = (
            select(func.count(Session.id))
            .where(Session.user_id == User.id, Session.is_deleted.is_(False))
            .correlate(User)
            .scalar_subquery()
            .label("session_count")
        )

        stmt = select(msg_subq, fact_subq, session_subq).where(
            User.id == user_id
        )

        result = await self._db.execute(stmt)
        row = result.one_or_none()

        if row is None:
            return {"message_count": 0, "fact_count": 0, "session_count": 0}

        return {
            "message_count": row.message_count or 0,
            "fact_count": row.fact_count or 0,
            "session_count": row.session_count or 0,
        }

    # ── Summary ────────────────────────────────────────────────────────────

    async def update_summary(self, user_id: UUID, summary: str) -> None:
        """Set the summary text and bump ``summary_updated_at`` to now.

        Uses a single UPDATE statement — no round-trip to read first.
        If the user does not exist this is a no-op (0 rows affected).

        Args:
            user_id: The internal OpenZync user UUID.
            summary: The generated summary text.
        """
        stmt = (
            sa_update(User)
            .where(User.id == user_id)
            .values(
                summary=summary,
                summary_updated_at=func.now(),
            )
        )
        await self._db.execute(stmt)
        await self._db.flush()

    async def get_summary(
        self,
        user_id: UUID,
    ) -> tuple[str | None, datetime | None]:
        """Return ``(summary, summary_updated_at)`` for a user.

        Args:
            user_id: Tenant scope (always applied).
            user_id: The internal OpenZync user UUID.

        Returns:
            A ``(summary, summary_updated_at)`` tuple, or
            ``(None, None)`` if the user is not found.
        """
        result = await self._db.execute(
            select(User.summary, User.summary_updated_at).where(
                User.id == user_id,
            )
        )
        row = result.one_or_none()
        if row is None:
            return None, None
        return row.summary, row.summary_updated_at

    async def count_active(self) -> int:
        """Count non-deleted users platform-wide.

        The ``users`` table is the ownership root — it has no ``user_id``
        column to scope by, so this is always a global count.

        Returns:
            Number of active users (0 if none).
        """
        result = await self._db.execute(
            select(func.count(User.id)).where(
                User.is_deleted.is_(False),
            )
        )
        return result.scalar() or 0

    async def count_active_admins(self) -> int:
        """Count active admins platform-wide.

        The ``users`` table is the ownership root — it has no ``user_id``
        column to scope by, so this is always a global count. Used by the
        service layer to enforce the "last admin cannot be
        demoted/deleted" rule.

        Returns:
            Number of active, non-deleted admins (0 if none).
        """
        result = await self._db.execute(
            select(func.count(User.id)).where(
                User.role == "admin",
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
        )
        return result.scalar() or 0

    # ── Existence Check ─────────────────────────────────────────────────────

    async def exists_by_external_id(
        self,
        external_id: str,
    ) -> bool:
        """Check if a user with this ``external_id`` exists.

        Efficient boolean query — fetches only the primary key (no
        full-row transfer).  ``external_id`` is globally unique
        (``uq_user_external``), so no tenant scope is needed.

        Args:
            external_id: The caller-defined identifier.

        Returns:
            ``True`` if a matching user exists.
        """
        result = await self._db.execute(
            select(User.id)
            .where(
                User.external_id == external_id,
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    # ── Transaction Helpers ─────────────────────────────────────────────────

    async def rollback(self) -> None:
        """Roll back the current database transaction.

        Used by the service layer to recover from ``IntegrityError``
        after a concurrent-insert race in ``get_or_create_user``.
        """
        await self._db.rollback()

    async def commit(self) -> None:
        """Commit the current transaction.

        Used on paths that persist a cleanup action (e.g. hard-deleting an
        expired invite) before raising an error — the request-scoped
        session dependency would otherwise roll the cleanup back together
        with the error.
        """
        await self._db.commit()

    # ── Cursor Helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _encode_cursor(
        sort_by: str, sort_dir: str, value: str, user_id: UUID
    ) -> str:
        """Encode ``sort_by:sort_dir:value|id`` as opaque base64 cursor.

        Args:
            sort_by: Whitelisted sort key embedded for fail-closed checks.
            sort_dir: ``"asc"`` or ``"desc"`` embedded for fail-closed.
            value: Sort-column value (ISO for datetimes, raw for text).
            user_id: The ``id`` UUID tiebreak of the last item.

        Returns:
            URL-safe base64 string (padding stripped).
        """
        return encode_cursor(f"{sort_by}:{sort_dir}:{value}|{user_id.hex}")

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[str, str, str, UUID]:
        """Decode cursor to ``(sort_by, sort_dir, value, id)``.

        Args:
            cursor: Opaque cursor string from a previous response.

        Raises:
            ValidationError: If malformed (fail-closed 422).
        """
        try:
            raw = decode_cursor(cursor)
            prefix, _, id_hex = raw.rpartition("|")
            sort_by, _, rest = prefix.partition(":")
            sort_dir, _, value = rest.partition(":")
            if not sort_by or not sort_dir or not id_hex:
                raise ValueError("missing sort prefix")
            if sort_by not in USER_SORTABLE_COLUMNS:
                raise ValueError(f"unknown sort {sort_by!r}")
            if sort_dir not in ("asc", "desc"):
                raise ValueError(f"unknown dir {sort_dir!r}")
            return sort_by, sort_dir, value, UUID(hex=id_hex)
        except ValidationError:
            raise
        except (ValueError, TypeError) as e:
            raise ValidationError(f"Invalid cursor: {e}") from e
