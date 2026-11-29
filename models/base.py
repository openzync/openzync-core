"""Declarative base and timestamp mixins for all OpenZync ORM models.

All domain models inherit from ``Base``. Mutable entities use ``TimestampMixin``
(created_at + updated_at). Append-only entities (audit_log, llm_usage) use
``CreatedAtMixin`` (created_at only).
"""

from datetime import datetime

from sqlalchemy import TIMESTAMP, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Shared declarative base for all OpenZync ORM models."""

    pass


class TimestampMixin:
    """Adds ``created_at`` and ``updated_at`` timestamp columns.

    ``updated_at`` is automatically updated on row modification via
    ``onupdate=func.now()`` at the SQLAlchemy level.
    """

    # note: plain mixin columns, not @declared_attr — the definitions never
    # use `cls`, so Declarative copies one identical Column per subclass
    # and type checkers see InstrumentedAttribute[datetime] on access.
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class CreatedAtMixin:
    """Adds only ``created_at`` — for immutable / append-only tables.

    These tables must never be updated; ``updated_at`` is intentionally absent
    to enforce immutability at the schema level.
    """

    # note: same as above — no `cls` use, so a plain annotated column.
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
