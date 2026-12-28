"""Durable Razorpay webhook idempotency store (H2).

SQLite-backed on the same db_path seam as Vault/Audit. Stores event ids only.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import SchemaInitializer, make_engine, run_write, write_session
from src.db.models import IdempotencyRow


_T = TypeVar("_T")


def _claim(session: Session, event_id: str) -> bool:
    result = session.connection().execute(
        insert(IdempotencyRow)
        .values(event_id=event_id, created_at=datetime.now(UTC).isoformat())
        .on_conflict_do_nothing()
    )
    return bool(result.rowcount)


class IdempotencyStore:
    """SQLite-backed event-id dedup. db_path injected."""

    def __init__(self, db_path: str | Path, *, engine: AsyncEngine | None = None) -> None:
        self.db_path = str(db_path)
        self.engine = engine or make_engine(self.db_path)
        self._schema = SchemaInitializer(self.engine)

    async def seen(self, event_id: str) -> bool:
        """Return True if this event_id was already marked."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            row = await session.get(IdempotencyRow, event_id)
        return row is not None

    @asynccontextmanager
    async def claim(self, event_id: str) -> AsyncIterator[AsyncSession | None]:
        """Commit the event ID only with its payment state and Audit entry."""
        await self._schema.ensure()
        async with write_session(self.engine) as session:
            claimed = await session.run_sync(_claim, event_id)
            yield session if claimed else None

    async def apply_once(self, event_id: str, operation: Callable[[Session], _T]) -> _T | None:
        """Commit an event with all its effects or return None for a duplicate."""
        await self._schema.ensure()

        def apply(session: Session) -> _T | None:
            return operation(session) if _claim(session, event_id) else None

        return await run_write(self.engine, apply)

    async def mark(self, event_id: str) -> bool:
        """Claim a standalone event with no additional side effects."""
        async with self.claim(event_id) as session:
            return session is not None

    async def unmark(self, event_id: str) -> None:
        """Drop a previously claimed event_id so a later retry can apply it."""
        await self._schema.ensure()
        async with write_session(self.engine) as session:
            row = await session.get(IdempotencyRow, event_id)
            if row is None:
                return
            await session.delete(row)
