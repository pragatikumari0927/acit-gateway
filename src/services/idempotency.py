"""Durable Razorpay webhook idempotency store (H2).

SQLite-backed on the same db_path seam as Vault/Audit. Stores event ids only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import OperationalError
from sqlmodel import SQLModel
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import make_engine
from src.db.models import IdempotencyRow


class IdempotencyStore:
    """SQLite-backed event-id dedup. db_path injected."""

    def __init__(self, db_path: str | Path, *, engine: AsyncEngine | None = None) -> None:
        self.db_path = str(db_path)
        self.engine = engine or make_engine(self.db_path)
        self._schema_initialized = False

    async def _ensure_schema_once(self) -> None:
        if self._schema_initialized:
            return
        last_error: Exception | None = None
        for _ in range(5):
            try:
                async with self.engine.begin() as conn:
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    await conn.run_sync(SQLModel.metadata.create_all)
                self._schema_initialized = True
                return
            except OperationalError as exc:
                last_error = exc
                text = str(exc).lower()
                if "already exists" in text:
                    self._schema_initialized = True
                    return
                if "locked" not in text and "busy" not in text:
                    raise
                await asyncio.sleep(0.05)
        if last_error is not None:
            raise last_error

    async def seen(self, event_id: str) -> bool:
        """Return True if this event_id was already marked."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(IdempotencyRow, event_id)
        return row is not None

    @asynccontextmanager
    async def claim(self, event_id: str) -> AsyncIterator[AsyncSession | None]:
        """Commit the event ID only with its payment state and Audit entry."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session, session.begin():
            result = await session.exec(
                insert(IdempotencyRow)
                .values(event_id=event_id, created_at=datetime.now(UTC).isoformat())
                .on_conflict_do_nothing()
            )
            yield session if result.rowcount else None

    async def mark(self, event_id: str) -> bool:
        """Claim a standalone event with no additional side effects."""
        async with self.claim(event_id) as session:
            return session is not None

    async def unmark(self, event_id: str) -> None:
        """Drop a previously claimed event_id so a later retry can apply it."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(IdempotencyRow, event_id)
            if row is None:
                return
            await session.delete(row)
            await session.commit()

