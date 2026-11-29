"""FastAPI dependency for async database session injection.

Provides :func:`get_db` — a FastAPI dependency that yields an
:class:`AsyncSession <sqlalchemy.ext.asyncio.AsyncSession>` from the
application's session factory, retrieved via ``request.app.state``.

Usage in a router:

    from fastapi import APIRouter, Depends
    from sqlalchemy.ext.asyncio import AsyncSession
    from dependencies.db import get_db

    router = APIRouter()

    @router.get("/items")
    async def list_items(db: AsyncSession = Depends(get_db)):
        ...

The session factory must be set on ``app.state.db_session_factory`` during
the application lifespan.  See ``openzync.core.db`` for the canonical
lifespan pattern.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from core.rbac import get_effective_permissions
from core.redis import get_redis_or_none
from core.rls import (
    init_context,
    release_tenant_context,
    set_bypass_rls,
    set_user_context,
)

logger = logging.getLogger(__name__)


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that provides an async DB session.

    Retrieves the session factory from ``request.app.state.db_session_factory``,
    opens a session, and yields it.  On exit, the session is closed.

    **Commits.**  The request's *data* is the service layer's job — use
    ``async with session.begin()`` in the service layer, or call
    ``await session.commit()`` explicitly.  This dependency commits the
    request's data once, after the handler returns.

    The RLS tenant context is bound **transaction-locally**
    (``core.rls``), so it is discarded by any commit — including the
    commit this dependency makes at the end of the request.  The session
    is an :class:`core.rls.RlsAsyncSession`, which re-binds the context to
    the transaction that follows every commit, so a mid-request commit
    never leaves the session un-tenanted.

    The session factory is expected to be an
    ``async_sessionmaker[AsyncSession]`` instance created during the app's
    lifespan using :func:`openzync.core.db.get_async_session`.

    Yields:
        An :class:`AsyncSession` bound to the application's engine.

    RLS context behavior by ``request.state.user_id`` value:

    * ``None`` — public endpoint: the context is initialised with an
      **empty** owner, so no user-scoped row is visible and no
      user-scoped write can succeed.
    * ``""`` / whitespace-only — fail-closed, treated exactly like
      ``None`` (empty owner, warning logged).
    * Valid UUID string — ``app.user_id`` set to that user.

    Raises:
        RuntimeError: If ``db_session_factory`` has not been set on
            ``app.state`` (e.g., the lifespan has not run).
    """
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "db_session_factory", None
    )

    if factory is None:
        raise RuntimeError(
            "db_session_factory not found on app.state. "
            "Ensure the application lifespan sets "
            "app.state.db_session_factory = get_async_session(engine)."
        )

    async with factory() as session:
        # ── Apply the RLS context ────────────────────────────
        # The context is bound TRANSACTION-LOCALLY: PostgreSQL discards
        # it when the transaction ends, so it can never survive onto a
        # pooled connection that the next request will use.  A statement
        # that runs without a bound context sees no rows at all — the
        # policies are fail-closed — so a lost context can never widen a
        # result set.
        #
        # The price is that a mid-request COMMIT discards the context.
        # ``RlsAsyncSession`` pays that price: it remembers the context
        # and re-applies it to the session's next transaction, so the
        # session keeps its own tenant on whichever connection it next
        # uses.
        user_id: str | None = getattr(request.state, "user_id", None)
        if user_id is not None and not user_id.strip():
            logger.warning(
                "skipping empty app.user_id RLS context: path=%s",
                request.url.path,
            )
            user_id = None
        try:
            await init_context(session, user_id)
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await release_tenant_context(session)


async def get_db_admin(
    request: Request,
) -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency providing an RLS-bypass session for grant holders.

    Same contract as :func:`get_db` (session from ``app.state.db_session_factory``)
    but with ``app.bypass_rls = 'true'`` and ``app.user_id`` set to the
    holder's own UUID — ownership checks pass for the holder's own rows
    while the bypass covers the rest.

    **The bypass is granted only after an explicit ``platform:manage``
    grant check** (``core.rbac.get_effective_permissions`` — role is
    label-only).  Fail-closed: if the check raises (no grant, Redis/DB
    error), no session is yielded and the bypass is never set.  Never
    enable the bypass from the JWT alone.

    The bypass is bound **transaction-locally** (``core.rls``), so it is
    discarded by any commit, including a mid-request one.  The session is
    an :class:`core.rls.RlsAsyncSession`, which re-binds the whole
    context (user ``app.user_id`` + bypass) to the transaction that follows every
    commit, so the bypass survives a mid-request commit and cannot
    outlive the transaction.

    Use in the permission-gated admin routers (``routers/admin_system.py``,
    ``routers/users.py`` member writes, ``routers/admin_invites.py``).

    Yields:
        An :class:`AsyncSession` with RLS bypassed for the
        ``platform:manage`` holder.

    Raises:
        RuntimeError: If ``db_session_factory`` has not been set on
            ``app.state``.
        HTTPException: 401/403 from the grant verification.
    """
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "db_session_factory", None
    )
    if factory is None:
        raise RuntimeError(
            "db_session_factory not found on app.state. "
            "Ensure the application lifespan sets "
            "app.state.db_session_factory = get_async_session(engine)."
        )

    from dependencies.auth import get_user_id

    user_id = await get_user_id(request)

    # ── 1. Verify the explicit grant on a clean session
    async with factory() as verify_session:
        # Same non-bypass RLS context as get_db: the permission lookup
        # must run under the user's own row visibility.
        try:
            await init_context(verify_session, user_id)
            redis = get_redis_or_none(request)
            if redis is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "type": "https://errors.openzync.tech/service_unavailable",
                        "title": "Service Unavailable",
                        "status": 503,
                        "detail": (
                            "The authorization cache is not configured. "
                            "Contact the administrator."
                        ),
                    },
                )
            permissions = await get_effective_permissions(
                redis, verify_session, UUID(user_id)
            )
            if "platform:manage" not in permissions:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "type": "https://errors.openzync.tech/authorization_error",
                        "title": "Insufficient Permissions",
                        "status": 403,
                        "detail": (
                            "This action requires the "
                            "'platform:manage' permission."
                        ),
                    },
                )
        finally:
            await release_tenant_context(verify_session)

    # ── 2. Open the bypass session only now that the check passed
    async with factory() as session:
        # Transaction-local scope: the bypass cannot outlive the
        # transaction, so it cannot stand on a pooled connection that the
        # next request will use.  ``RlsAsyncSession`` re-binds it to the
        # transaction that follows every commit, so the bypass survives a
        # mid-request commit too.
        await set_user_context(session, user_id)
        await set_bypass_rls(session, True)
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await release_tenant_context(session)
