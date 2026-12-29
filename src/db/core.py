"""SQLite WAL and PostgreSQL engines with a shared service interface."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from contextvars import copy_context
from pathlib import Path
from threading import Event
from typing import Any, TypeVar
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, create_engine, event, make_url
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db import schema

# All services backed by the same async engine compete for one SQLite writer.
# A weak key lets temporary databases and disposed app lifespans go away.
_writers: WeakKeyDictionary[AsyncEngine, asyncio.Lock] = WeakKeyDictionary()


_T = TypeVar("_T")


class _FileWriter:
    """One lazy worker per file engine, independent of the SDK's thread pool."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.db = create_engine(engine.url.set(drivername="sqlite"), pool_size=1, max_overflow=0)
        self.worker: ThreadPoolExecutor | None = None
        event.listen(self.db, "connect", _set_sqlite_pragma)
        event.listen(engine.sync_engine, "engine_disposed", self.dispose)

    def submit(self, work: Callable[[], _T]) -> asyncio.Future[_T]:
        if self.worker is None:
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="acit-sqlite")
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(self.worker, copy_context().run, work)

    def dispose(self, _: Engine) -> None:
        self.db.dispose()
        if self.worker is not None:
            self.worker.shutdown(wait=False)
            self.worker = None


_file_writers: WeakKeyDictionary[AsyncEngine, _FileWriter] = WeakKeyDictionary()


def insert_for(
    session: Session | AsyncSession, model: type[SQLModel]
) -> postgresql.Insert | sqlite.Insert:
    """Use the connected dialect's ON CONFLICT implementation."""
    if session.get_bind().dialect.name == "postgresql":
        return postgresql.insert(model)
    return sqlite.insert(model)


def _writer_lock(engine: AsyncEngine) -> asyncio.Lock | nullcontext[None]:
    """Queue local writers before they borrow connections. SQLite still coordinates processes."""
    if engine.dialect.name == "postgresql":
        return nullcontext()
    return _writers.setdefault(engine, asyncio.Lock())


@asynccontextmanager
async def write_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Hold the writer slot through commit or rollback. Nested writes reuse this session."""
    async with _writer_lock(engine), AsyncSession(engine) as session, session.begin():
        yield session


async def run_write(engine: AsyncEngine, operation: Callable[[Session], _T]) -> _T:
    """Run an atomic operation on the pool or the dedicated SQLite file worker."""
    async with _writer_lock(engine):
        writer = _file_writers.get(engine)
        if writer is None:
            # An in-memory database belongs to the existing connection. Also
            # respect externally supplied engines and their connection setup.
            async with AsyncSession(engine) as session, session.begin():
                return await session.run_sync(operation)

        cancelled = Event()

        def run_transaction() -> _T:
            with Session(writer.db) as session, session.begin():
                if cancelled.is_set():
                    raise asyncio.CancelledError
                result = operation(session)
                # Flush before the last cancellation check. The final INSERT
                # can block too. Once COMMIT starts its result is authoritative.
                if session.in_transaction():
                    session.flush()
                if cancelled.is_set():
                    raise asyncio.CancelledError
                return result

        # Cancellation cannot interrupt a running SQLite call. Keep the slot
        # until the worker has committed or rolled back and returned its connection.
        task = writer.submit(run_transaction)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            finished = asyncio.gather(task, return_exceptions=True)
            while not finished.done():
                try:
                    await asyncio.shield(finished)
                except asyncio.CancelledError:
                    continue
            raise


class SchemaInitializer:
    """Check tables once per service, including services opened outside FastAPI lifespan."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._lock = asyncio.Lock()
        self._ready = False

    async def ensure(self) -> None:
        """Allow a cold reader to use an existing WAL database during a write."""
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            for attempt in range(5):
                try:
                    await self._prepare()
                except OperationalError as exc:
                    # Other processes can be opening the same database for the first time.
                    if attempt == 4 or not any(
                        cause in str(exc).lower() for cause in ("busy", "locked", "already exists")
                    ):
                        raise
                    await asyncio.sleep(0.05)
                else:
                    self._ready = True
                    return

    async def _prepare(self) -> None:
        async with self._engine.connect() as conn:
            if await conn.run_sync(schema.current):
                return
        # Release the read connection before queuing. Recheck under the install lock.
        async with _writer_lock(self._engine), self._engine.begin() as conn:
            await conn.run_sync(schema.upgrade)


def make_engine(db_path: str | Path) -> AsyncEngine:
    """Open a SQLite path or a PostgreSQL URL without treating a DSN as a filename."""
    if isinstance(db_path, str) and "://" in db_path:
        if db_path.startswith(("postgresql://", "postgresql+asyncpg://")):
            pg_url = make_url(db_path).set(drivername="postgresql+asyncpg")
            if not pg_url.database:
                raise ValueError("PostgreSQL database name required")
            return create_async_engine(
                pg_url,
                pool_size=5,
                max_overflow=0,
                isolation_level="READ COMMITTED",
                connect_args={"server_settings": {"lock_timeout": "5s"}},
                hide_parameters=True,
            )
        if not db_path.startswith(("sqlite:///", "sqlite+aiosqlite:///")):
            raise ValueError("Unsupported database URL")
        db_path = db_path.split(":///", 1)[1]
    if not db_path:
        raise ValueError("Database path required")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite+aiosqlite:///{db_path}"
    if str(db_path) == ":memory:":
        # The database lives on a single connection. Only one session may own
        # it at a time or a concurrent reader can roll back a writer's claim.
        engine = create_async_engine(
            url, poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0
        )
    else:
        # Keep the five-connection budget. A single synchronous connection
        # serves complete transactions without yielding between statements.
        engine = create_async_engine(url, pool_size=4, max_overflow=0)
        _file_writers[engine] = _FileWriter(engine)

    event.listen(engine.sync_engine, "connect", _set_sqlite_pragma)
    return engine


def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


async def get_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Yield an AsyncSession bound to the given engine."""
    async with AsyncSession(engine) as session:
        yield session
