"""Users repository + pbkdf2 password hashing (stdlib only)."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import UserRow

_ITERATIONS = 120_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    return f"pbkdf2${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False


class UsersRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, username: str, password: str, is_admin: bool = False) -> UserRow:
        row = UserRow(username=username, password_hash=hash_password(password), is_admin=is_admin)
        self.session.add(row)
        await self.session.flush()
        return row

    async def get(self, username: str) -> UserRow | None:
        return await self.session.get(UserRow, username)

    async def verify(self, username: str, password: str) -> UserRow | None:
        row = await self.get(username)
        if row is not None and verify_password(password, row.password_hash):
            return row
        return None

    async def count(self) -> int:
        return int(await self.session.scalar(select(func.count(UserRow.username))) or 0)

    async def list_all(self) -> list[UserRow]:
        rows = await self.session.scalars(select(UserRow).order_by(UserRow.username))
        return list(rows)

    async def delete(self, username: str) -> bool:
        result = await self.session.execute(delete(UserRow).where(UserRow.username == username))
        return bool(getattr(result, "rowcount", 0) or 0)
