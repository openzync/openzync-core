"""Integration tests for SessionRepository — CRUD with real PostgreSQL.

Requires testcontainers PostgreSQL.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from repositories.project_repository import ProjectRepository
from repositories.session_repository import SessionRepository
from repositories.user_repository import UserRepository

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
class TestSessionRepository:
    """SessionRepository CRUD tests."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")

    async def _seed_user(self, repo: UserRepository) -> UUID:
        user = await repo.create(
            external_id="session_test_user",
            name="Session Tester",
        )
        return user.id

    async def _seed_project(
        self, user_repo: UserRepository, project_repo: ProjectRepository
    ) -> tuple[UUID, UUID]:
        """Create a user and a project, return (user_id, project_id)."""
        user_id = await self._seed_user(user_repo)
        project = await project_repo.create(
            user_id=user_id,
            name="Session Test Project",
            created_by=user_id,
        )
        await project_repo.add_member(
            project_id=project.id, user_id=user_id, role="owner", status="active"
        )
        return user_id, project.id

    async def test_create_session(self, engine) -> None:
        """Creating a session returns the session with generated fields."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            session = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="test_session",
            )
            assert session.id is not None
            assert session.external_id == "test_session"
            assert session.is_active is True
            assert session.is_deleted is False

    async def test_no_auto_created_default_session(self, engine) -> None:
        """Sessions are NOT auto-created — no ``__default__`` until explicit.

        The old ``get_or_create_default`` behaviour was removed; a
        ``__default__`` session must only exist if the caller explicitly
        creates one with that external ID.
        """
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            # No session exists yet → lookup returns None (no auto-create)
            found = await session_repo.get_by_external_id(
                user_id, project_id, "__default__"
            )
            assert found is None, (
                "No __default__ session may exist until explicitly created"
            )

            # Explicit creation with the reserved name is still allowed
            created = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="__default__",
            )
            assert created.id is not None
            assert created.external_id == "__default__"

    async def test_get_by_external_id_found(self, engine) -> None:
        """get_by_external_id returns the matching session."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            created = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="find_me",
            )
            found = await session_repo.get_by_external_id(
                user_id, project_id, "find_me"
            )
            assert found is not None
            assert found.id == created.id

    async def test_get_by_external_id_not_found(self, engine) -> None:
        """get_by_external_id returns None for non-existent session."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            found = await session_repo.get_by_external_id(
                user_id, project_id, "nonexistent"
            )
            assert found is None

    async def test_list_sessions(self, engine) -> None:
        """List returns sessions for a project."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="session_1",
            )
            await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="session_2",
            )

            sessions, cursor = await session_repo.list(
                user_id, project_id, limit=10
            )
            assert len(sessions) == 2
            assert cursor is None  # no more pages

    async def test_close_session(self, engine) -> None:
        """Close marks a session as closed."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            session = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="close_me",
            )
            closed = await session_repo.close(user_id, session.id)
            assert closed is not None
            assert closed.closed_at is not None

    async def test_soft_delete_session(self, engine) -> None:
        """Soft delete marks session as deleted."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            session = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="delete_me",
            )
            deleted = await session_repo.soft_delete(user_id, session.id)
            assert deleted is not None
            assert deleted.is_deleted is True

    async def test_create_duplicate_external_id_raises(self, engine) -> None:
        """Duplicate (project_id, external_id) violates the unique guard (409)."""
        import uuid

        from sqlalchemy.exc import IntegrityError

        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            external_id = f"dup_{uuid.uuid4().hex[:8]}"
            await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id=external_id,
            )
            with pytest.raises(IntegrityError):
                await session_repo.create(
                    user_id=user_id,
                    project_id=project_id,
                    created_by=user_id,
                    external_id=external_id,
                )

    async def test_close_is_idempotent(self, engine) -> None:
        """Closing an already-closed session returns it as-is."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            session = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="close_twice",
            )
            first = await session_repo.close(user_id, session.id)
            assert first is not None and first.closed_at is not None
            second = await session_repo.close(user_id, session.id)
            assert second is not None
            assert second.closed_at == first.closed_at

    async def test_member_scope_active_sees_pending_misses(
        self, engine
    ) -> None:
        """Active members resolve sessions; pending invitees resolve nothing."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="scoped_session",
            )
            # Owner seeded active in _seed_project → resolves.
            assert await session_repo.get_by_external_id(
                user_id, project_id, "scoped_session"
            ) is not None

            pending = await user_repo.create(external_id="pending_invitee")
            await project_repo.add_member(
                project_id=project_id, user_id=pending.id, status="pending"
            )
            # Pending invitee → invisible (HTTP layer maps to 404).
            assert await session_repo.get_by_external_id(
                pending.id, project_id, "scoped_session"
            ) is None



    async def test_message_count(self, engine) -> None:
        """message_count returns 0 for empty session."""
        async with AsyncSession(engine) as db:
            user_repo = UserRepository(db)
            project_repo = ProjectRepository(db)
            session_repo = SessionRepository(db)
            user_id, project_id = await self._seed_project(user_repo, project_repo)

            session = await session_repo.create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id="count_test",
            )
            count = await session_repo.message_count(session.id)
            assert count == 0
