"""FastAPI dependencies: sessions, container, current user."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from utils import sessions as session_store


def get_container(request: Request):  # type: ignore[no-untyped-def]
    return request.app.state.container


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    container = request.app.state.container
    async with container.db.session() as session:
        yield session


ContainerDep = Depends(get_container)
SessionDep = Depends(get_session)


async def get_current_user(request: Request) -> str:
    token = request.cookies.get(session_store.SESSION_COOKIE)
    username = session_store.get(token)
    if username is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="not authenticated")
    return username


UserDep = Depends(get_current_user)


async def get_admin_user(request: Request, username: str = UserDep) -> str:
    container = request.app.state.container
    if username not in container.settings.admin_list:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="admin only")
    return username


AdminDep = Depends(get_admin_user)
