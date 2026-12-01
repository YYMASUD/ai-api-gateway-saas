"""Worker test harness: fake session_scope and fake Redis; no external services.

The fake session doesn't try to interpret SQL -- that would be re-implementing
SQLAlchemy. Instead, tests patch ``session.execute`` themselves and assert on
what the job writes or returns, which is the contract that matters.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any, SupportsBytes, SupportsIndex

import pytest


class FakeSession:
    """Minimal AsyncSession double with seeded routes and commit tracking."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.commit_calls = 0
        self.rollback_calls = 0
        self.executes: list[Any] = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commit_calls += 1

    async def rollback(self) -> None:
        self.rollback_calls += 1

    async def execute(self, stmt: Any) -> _Result:
        self.executes.append(stmt)
        return _Result([])


class _Result:
    """Minimal async result object covering the methods the jobs call."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> _Result:
        return self

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        return self._rows[0] if self._rows else 0

    def __iter__(self) -> Iterable[Any]:
        return iter(self._rows)


@asynccontextmanager
async def fake_session_scope(
    session: FakeSession | None = None,
) -> AsyncIterator[FakeSession]:
    """Drop-in replacement for worker_app.db.session_scope."""
    sess = session or FakeSession()
    yield sess
    try:
        await sess.commit()
    except Exception:
        await sess.rollback()
        raise


@pytest.fixture
def session() -> FakeSession:
    return FakeSession()


class FakeRedis:
    """In-memory Redis with the ops the jobs use."""

    def __init__(self, fail: bool = False) -> None:
        self.store: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail
        self.set_calls = 0
        self.deletes: list[str] = []

    async def get(self, key: str) -> bytes | None:
        if self.fail:
            raise RuntimeError("redis down")
        return self.store.get(key)

    async def set(
        self,
        key: str,
        value: str | bytes | bytearray | Iterable[SupportsIndex] | SupportsBytes,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        self.set_calls += 1
        if self.fail:
            raise RuntimeError("redis down")
        if nx and key in self.store:
            return False
        self.store[key] = value.encode() if isinstance(value, str) else bytes(value)
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> None:
        self.deletes.append(key)
        self.store.pop(key, None)
        self.ttls.pop(key, None)
