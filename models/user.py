"""User model — represents an end-user (ownership root, no org layer).

Users are identified by an ``external_id`` chosen by the calling application
(e.g., a UUID from the customer's auth system). The ``external_id``
is globally unique (``uq_user_external``).
"""

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin

# The 8 strings must match core.rbac.ALL_PERMISSIONS (compared by value,
# not imported — rbac imports repositories which import models).
UserRole = Literal["admin", "member"]
UserPermission = Literal[
    "project:read",
    "project:write",
    "project:manage",
    "configuration:read",
    "configuration:write",
    "members:read",
    "members:write",
    "platform:manage",
]


class User(TimestampMixin, Base):
    """An end-user. Row ownership root — every other row carries a
    ``user_id`` FK to this table with ``ON DELETE CASCADE``.

    ``is_email_verified`` is a derived flag (``email_verified_at IS NOT
    NULL``). ``role``/``permissions`` are Literal-typed with CHECKs
    (``ck_users_role``, ``ck_users_permissions_subset``).

    Attributes:
        id: UUID primary key.
        external_id: Caller-chosen identifier for this user
            (e.g., ``customer-abc-123``).
        name: Optional display name.
        email: Optional email address.
        metadata: Arbitrary JSONB metadata.
        is_active: Soft toggle for deactivation.
        invited_by_id: UUID of the user who invited this user via the
            invite flow (``NULL`` for self-registered / root / pre-existing
            users).
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 'metadata' is reserved by SQLAlchemy — use trailing underscore for the
    # Python attribute and map to the DB column via name="metadata".
    metadata_: Mapped[dict] = mapped_column(
        JSONB,
        name="metadata",
        nullable=False,
        default=dict,
        server_default="{}",
    )
    role: Mapped[UserRole] = mapped_column(
        String(50),
        nullable=False,
        default="member",
        server_default="member",
    )
    permissions: Mapped[list[UserPermission]] = mapped_column(
        ARRAY(String),
        nullable=False,
        default=list,
        server_default="{}",
        comment=(
            "Permission strings; empty = wildcard via role (admin); "
            "member = member defaults ∪ optional grants."
        ),
    )
    password_hash: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="bcrypt hash — set only for dashboard users (email/password auth).",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    # First-login password reset gate — True for the seeded root user (whose
    # password is operator-chosen at POST /v1/auth/setup) until they set a
    # real password.  Enforced in
    # dependencies/auth.py get_dashboard_user.
    must_change_password: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    is_deleted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    summary_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    mfa_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    invite_token_hash: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment=(
            "SHA-256 hash of the pending admin-invite token.  Non-NULL means "
            "this user was invited but has not yet accepted; NULL after accept "
            "or revoke."
        ),
    )
    invited_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment=(
            "User who invited this user (invite flow only).  NULL for "
            "self-registered, root, and pre-existing users; SET NULL when "
            "the inviter is hard-deleted."
        ),
    )
    config_override: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default="{}",
        comment="Per-user config overrides layered over the platform org "
        "config (user wins).  See services/user_config_service.",
    )

    __table_args__ = (
        UniqueConstraint(
            "external_id",
            name="uq_user_external",
        ),
        CheckConstraint("role IN ('admin', 'member')", name="ck_users_role"),
        CheckConstraint(
            "permissions <@ ARRAY['project:read','project:write',"
            "'project:manage','configuration:read','configuration:write',"
            "'members:read','members:write','platform:manage']::varchar[]",
            name="ck_users_permissions_subset",
        ),
        Index("ix_user_email_unique", "email", postgresql_where=text("email IS NOT NULL AND is_deleted = false")),
        Index(
            "ix_user_invite_token_hash",
            "invite_token_hash",
            postgresql_where=text("invite_token_hash IS NOT NULL"),
        ),
    )

    @hybrid_property
    def is_email_verified(self) -> bool:
        return self.email_verified_at is not None

    @is_email_verified.expression
    def is_email_verified(cls) -> bool:
        return cls.email_verified_at.is_not(None)

    def __repr__(self) -> str:
        return (
            f"<User id={self.id} "
            f"external={self.external_id!r}>"
        )
