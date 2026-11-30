"""Custom instruction model — domain-specific text snippets for extraction guidance.

Each row represents a named instruction scoped to a user and extraction
domain.  Instructions are injected into LLM prompts to guide extraction
behavior.
"""

from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from typing import Literal

from models.base import Base, TimestampMixin

CustomInstructionScope = Literal["extraction", "user_summary"]


class CustomInstruction(TimestampMixin, Base):
    """A named instruction snippet guiding LLM extraction behavior.

    Scope is typed as ``CustomInstructionScope`` (``"extraction"`` or
    ``"user_summary"``), Literal-annotated and CHECK-backed via
    ``ck_custom_instructions_scope``.

    Attributes:
        id: UUID primary key, generated server-side.
        user_id: Foreign key to the owning user.
        scope: Instruction scope — ``extraction`` or ``user_summary``.
        name: Human-readable label (e.g. ``legal_domain``, ``healthcare``).
        text: The instruction text content injected into extraction prompts.
    """

    __tablename__ = "custom_instructions"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('extraction', 'user_summary')",
            name="ck_custom_instructions_scope",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope: Mapped[CustomInstructionScope] = mapped_column(
        String(50), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)

    def __repr__(self) -> str:
        return (
            f"<CustomInstruction id={self.id} name={self.name!r} "
            f"scope={self.scope!r}>"
        )
