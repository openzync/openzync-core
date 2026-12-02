"""Repository base — shared transaction boundary for repositories.

Repositories own their session's commit/rollback so services never touch
``AsyncSession`` transaction methods directly (DDD: the DB session is
repository infrastructure, not service logic).
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession


class RepositoryBase:
    """Shared session + transaction boundary for repositories.

    Args:
        db: An async SQLAlchemy session.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def commit(self) -> None:
        """Commit the current transaction."""
        await self._db.commit()

    async def rollback(self) -> None:
        """Roll back the current transaction."""
        await self._db.rollback()
