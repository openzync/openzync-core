"""Repository for custom instruction CRUD operations.

Follows the ``WebhookRepository`` pattern — thin data access with
``AsyncSession`` injection, typed returns, and no business logic.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import ValidationError
from models.custom_instruction import CustomInstruction, CustomInstructionScope


class CustomInstructionRepository:
    """All database access for custom instructions.

    Every public method is async and returns domain ORM models or ``None``.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_by_scope(
        self,
        user_id: uuid.UUID,
        scope: CustomInstructionScope,
    ) -> list[CustomInstruction]:
        """Fetch instructions for a given scope.

        Args:
            user_id: The owning user UUID.
            scope: Instruction scope (``extraction`` or ``user_summary``).

        Returns:
            Ordered list of matching ``CustomInstruction`` objects, ordered
            by name alphabetically.
        """
        conditions = [
            CustomInstruction.user_id == user_id,
            CustomInstruction.scope == scope,
        ]

        result = await self._db.execute(
            select(CustomInstruction).where(*conditions).order_by(CustomInstruction.name)
        )
        return list(result.scalars().all())

    async def set_by_scope(
        self,
        user_id: uuid.UUID,
        scope: CustomInstructionScope,
        instructions: list[dict],
    ) -> list[CustomInstruction]:
        """Atomically replace all instructions for a scope.

        Deletes all existing rows matching the key, then bulk-inserts the
        provided instruction dicts.  Duplicate-name rejection lives in the
        service layer; a concurrent write that slips past it surfaces here
        as ``ValidationError`` via the unique index (fail-loud, no retry).

        Args:
            user_id: The owning user UUID.
            scope: Instruction scope.
            instructions: List of ``{name, text}`` dicts to insert.

        Returns:
            The newly created ``CustomInstruction`` objects with server-side
            defaults populated (id, created_at, updated_at).

        Raises:
            ValidationError: If the unique index rejects the insert because
                a concurrent write created the same name (422).
        """
        # Delete all existing for this scope
        delete_conditions = [
            CustomInstruction.user_id == user_id,
            CustomInstruction.scope == scope,
        ]

        await self._db.execute(
            delete(CustomInstruction).where(*delete_conditions)
        )

        # Bulk insert the new ones
        new_instructions: list[CustomInstruction] = []
        for instr in instructions:
            obj = CustomInstruction(
                user_id=user_id,
                scope=scope,
                name=instr["name"],
                text=instr["text"],
            )
            self._db.add(obj)
            new_instructions.append(obj)

        try:
            await self._db.flush()
        except IntegrityError as exc:
            raise ValidationError(
                "Duplicate custom instruction names "
                "(concurrent write conflict)",
            ) from exc

        # Refresh so server-side defaults (id, created_at, updated_at)
        # are populated into the Python objects.  Bounded by the request
        # max_length=50, so no batch-select restructuring needed.
        for obj in new_instructions:
            await self._db.refresh(obj)

        return new_instructions

    async def delete_by_scope(
        self,
        user_id: uuid.UUID,
        scope: CustomInstructionScope,
    ) -> None:
        """Delete all instructions for a scope.

        Args:
            user_id: The owning user UUID.
            scope: Instruction scope.
        """
        del_conds = [
            CustomInstruction.user_id == user_id,
            CustomInstruction.scope == scope,
        ]

        await self._db.execute(delete(CustomInstruction).where(*del_conds))
        await self._db.flush()
