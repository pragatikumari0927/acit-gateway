"""Disposable databases for opt-in PostgreSQL tests and local comparisons."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import create_async_engine


@asynccontextmanager
async def temporary_postgres() -> AsyncIterator[str]:
    """Create and remove only a fresh random database on an explicit test server."""
    url = make_url(os.environ["ACIT_TEST_POSTGRES_URL"])
    if url.drivername not in ("postgresql", "postgresql+asyncpg") or url.query:
        raise ValueError("Use a PostgreSQL test URL without query overrides")
    url = url.set(drivername="postgresql+asyncpg")
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    name = "acit_test_" + uuid4().hex
    try:
        async with admin.connect() as conn:
            await conn.exec_driver_sql("CREATE DATABASE " + name)
            try:
                yield url.set(database=name).render_as_string(hide_password=False)
            finally:
                await conn.exec_driver_sql("DROP DATABASE " + name)
    finally:
        await admin.dispose()
