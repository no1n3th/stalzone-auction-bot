"""Auth routes: register / login / logout / me / user management."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status

from database.repositories.users import UsersRepository
from utils import sessions as session_store
from web.deps import AdminDep, ContainerDep, SessionDep, UserDep
from web.schemas import LoginRequest, RegisterRequest, UserResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest, container: Any = ContainerDep, session: Any = SessionDep
) -> Any:
    repo = UsersRepository(session)
    existing = await repo.get(body.username)
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="username taken")
    users_count = await repo.count()
    is_admin = users_count == 0 or body.username in container.settings.admin_list
    row = await repo.create(body.username, body.password, is_admin=is_admin)
    return UserResponse(username=row.username, is_admin=row.is_admin)


@router.post("/login", response_model=UserResponse)
async def login(
    body: LoginRequest, response: Response, container: Any = ContainerDep, session: Any = SessionDep
) -> Any:
    repo = UsersRepository(session)
    row = await repo.verify(body.username, body.password)
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")
    token = session_store.create(row.username)
    response.set_cookie(
        session_store.SESSION_COOKIE,
        token,
        max_age=container.settings.session_ttl_hours * 3600,
        httponly=True,
        samesite="lax",
    )
    return UserResponse(username=row.username, is_admin=row.is_admin)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    session_store.drop(request.cookies.get(session_store.SESSION_COOKIE))
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(session_store.SESSION_COOKIE)
    return response


@router.get("/me", response_model=UserResponse)
async def me(username: str = UserDep, session: Any = SessionDep) -> Any:
    row = await UsersRepository(session).get(username)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="user not found")
    return UserResponse(username=row.username, is_admin=row.is_admin)


@router.get("/users", response_model=list[UserResponse])
async def users_list(_admin: str = AdminDep, session: Any = SessionDep) -> Any:
    rows = await UsersRepository(session).list_all()
    return [UserResponse(username=r.username, is_admin=r.is_admin) for r in rows]


@router.delete("/users/{username}", status_code=status.HTTP_204_NO_CONTENT)
async def users_delete(
    username: str, _admin: str = AdminDep, session: Any = SessionDep
) -> Response:
    if not await UsersRepository(session).delete(username):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="user not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
