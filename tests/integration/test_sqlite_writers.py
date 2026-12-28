"""Exercise SQLite writer scheduling through the public storage services."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.pool import Pool

from src.db.core import make_engine
from src.services.audit import AuditLogger
from src.services.idempotency import IdempotencyStore
from src.services.vault import Vault

pytestmark = pytest.mark.asyncio


async def test_waiting_writers_leave_connections_for_readers(tmp_path: Path) -> None:
    database = tmp_path / "shared.db"
    engine = make_engine(database)
    vault = Vault(database, engine=engine)
    audit = AuditLogger(database, engine=engine)
    store = IdempotencyStore(database, engine=engine)
    other = IdempotencyStore(tmp_path / "other.db")
    entered = [asyncio.Event() for _ in range(3)]
    checkouts = 0

    def count_connections(*args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    async def append() -> None:
        entered[0].set()
        await audit.log_entry({"action": "checkout.execute", "outcome": "refusal"})

    async def deny() -> None:
        entered[1].set()
        await vault.add_to_denylist("agent")

    async def claim() -> None:
        entered[2].set()
        await store.mark("next")

    try:
        assert not await vault.is_denied("agent")
        assert await audit.verify_chain()
        async with asyncio.TaskGroup() as tasks:
            async with store.claim("held") as session:
                assert session is not None
                # Warm a second connection. WAL readers see only committed data.
                assert not await asyncio.wait_for(store.seen("held"), timeout=5)
                event.listen(Pool, "checkout", count_connections)
                try:
                    tasks.create_task(append())
                    tasks.create_task(deny())
                    tasks.create_task(claim())
                    await asyncio.gather(*(signal.wait() for signal in entered))
                    waiting_checkouts = checkouts
                finally:
                    event.remove(Pool, "checkout", count_connections)
                assert not await asyncio.wait_for(vault.is_denied("agent"), timeout=5)
                assert await asyncio.wait_for(other.mark("unrelated"), timeout=5)
        assert waiting_checkouts == 0
        assert await vault.is_denied("agent")
        assert await store.seen("held") and await store.seen("next")
        assert len(await audit.get_full_chain()) == 1 and await audit.verify_chain()
    finally:
        await engine.dispose()
        await other.engine.dispose()


async def test_cancelled_waiter_and_rolled_back_claim_do_not_block_next_writer(
    tmp_path: Path
) -> None:
    store = IdempotencyStore(tmp_path / "cancel.db")
    entered = asyncio.Event()

    async def waiter() -> None:
        entered.set()
        await store.mark("cancelled")

    try:
        with pytest.raises(RuntimeError, match="rollback"):
            async with store.claim("held"):
                task = asyncio.create_task(waiter())
                await entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                raise RuntimeError("rollback")
        assert not await store.seen("cancelled")
        assert await asyncio.wait_for(store.mark("held"), timeout=5)
    finally:
        await store.engine.dispose()


@pytest.mark.parametrize("service", ["vault", "audit", "events"])
async def test_concurrent_first_reads_initialize_each_service_once(
    tmp_path: Path, service: str
) -> None:
    database = tmp_path / "cold.db"
    engine = make_engine(database)
    vault = Vault(database, engine=engine)
    audit = AuditLogger(database, engine=engine)
    store = IdempotencyStore(database, engine=engine)
    checkouts = 0

    # Lifespan normally creates the tables before services receive requests.
    await IdempotencyStore(database, engine=engine).seen("startup")

    @event.listens_for(engine.sync_engine, "checkout")
    def count_connections(*args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    async def read() -> None:
        if service == "vault":
            assert not await vault.has_agent("agent")
        elif service == "audit":
            assert await audit.get_full_chain() == []
        else:
            assert not await store.seen("event")

    try:
        await asyncio.gather(*(read() for _ in range(8)))
        assert checkouts == 9  # One schema check and eight independent reads.
    finally:
        await engine.dispose()


async def test_first_read_of_existing_tables_does_not_wait_for_a_writer(tmp_path: Path) -> None:
    database = tmp_path / "read.db"
    engine = make_engine(database)
    try:
        async with IdempotencyStore(database, engine=engine).claim("held"):
            async with asyncio.timeout(5):
                assert not await Vault(database, engine=engine).is_denied("other")
                assert not await IdempotencyStore(database, engine=engine).seen("held")
                assert await AuditLogger(database, engine=engine).verify_chain()
    finally:
        await engine.dispose()


async def test_memory_database_does_not_lend_out_a_connection_during_a_claim() -> None:
    store = IdempotencyStore(":memory:")
    entered = asyncio.Event()
    checkouts = 0

    def count_connections(*args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    async def read() -> bool:
        entered.set()
        return await store.seen("held")

    try:
        async with store.claim("held"):
            event.listen(store.engine.sync_engine, "checkout", count_connections)
            reader = asyncio.create_task(read())
            await entered.wait()
            overlapping = checkouts
        assert await asyncio.wait_for(reader, timeout=5)
        assert overlapping == 0
        assert await store.seen("held")
        audit = AuditLogger(":memory:", engine=store.engine)
        await audit.log_entry({"action": "checkout.execute", "outcome": "refusal"})
        assert len(await audit.get_full_chain()) == 1 and await audit.verify_chain()
    finally:
        await store.engine.dispose()


@pytest.mark.parametrize("message", ["database is locked", "disk I/O error"])
async def test_schema_check_recovers_from_failure(tmp_path: Path, message: str) -> None:
    from sqlalchemy.exc import OperationalError

    store = IdempotencyStore(tmp_path / "startup.db")

    @event.listens_for(store.engine.sync_engine, "before_cursor_execute", once=True)
    def fail_once(*args: object) -> None:
        raise OperationalError("schema check", (), RuntimeError(message))

    try:
        if message == "disk I/O error":
            with pytest.raises(OperationalError, match=message):
                await store.mark("event")
        # Busy databases get an internal retry. Other errors require a new request.
        assert await store.mark("event")
        assert not await store.mark("event")
    finally:
        await store.engine.dispose()


async def test_bursts_reuse_a_bounded_file_connection_pool(tmp_path: Path) -> None:
    """The worker and readers together must fit in five connections."""
    path = tmp_path / "burst.db"
    vault = Vault(path)
    audit = AuditLogger(path, engine=vault.engine)
    opened = closed = 0

    def connect(*args: object) -> None:
        nonlocal opened
        opened += 1

    def close(*args: object) -> None:
        nonlocal closed
        closed += 1

    event.listen(Pool, "connect", connect)
    event.listen(Pool, "close", close)
    entry = {"action": "checkout.execute", "outcome": "refusal"}
    try:
        await vault.add_to_denylist("blocked")
        for _ in range(2):
            await audit.log_entry(entry)
            assert all(await asyncio.gather(*(vault.is_denied("blocked") for _ in range(64))))
        assert 2 <= opened <= 5
        await vault.engine.dispose()
        assert closed == opened
        await audit.log_entry(entry)
        assert len(await audit.get_full_chain()) == 3 and await audit.verify_chain()
    finally:
        event.remove(Pool, "connect", connect)
        event.remove(Pool, "close", close)
        await vault.engine.dispose()


async def test_audit_commit_does_not_need_the_request_loop(tmp_path: Path) -> None:
    """Another connection must see the commit even when the event loop is occupied."""
    path = tmp_path / "pause.db"
    audit = AuditLogger(path)
    await audit.verify_chain()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    observing = threading.Event()
    done = loop.create_future()

    def observe() -> None:
        # Hold the event loop here until the writer finishes. BEGIN IMMEDIATE
        # on the second connection waits for the original transaction to end.
        db = sqlite3.connect(path, timeout=5)
        try:
            observing.set()
            db.execute("BEGIN IMMEDIATE")
            done.set_result(db.execute("SELECT count(*) FROM audit").fetchone()[0])
        except Exception as exc:
            done.set_exception(exc)
        finally:
            db.close()

    def on_begin(conn, cursor, sql, *args):
        if sql == "BEGIN IMMEDIATE" and conn.engine.url.database == str(path):
            assert threading.get_ident() != loop_thread
            loop.call_soon_threadsafe(observe)
            assert observing.wait(5)

    event.listen(Engine, "after_cursor_execute", on_begin)
    try:
        await audit.log_entry({"action": "checkout.execute", "outcome": "refusal"})
        assert await asyncio.wait_for(done, 5) == 1
        assert await audit.verify_chain()
    finally:
        event.remove(Engine, "after_cursor_execute", on_begin)
        await audit.engine.dispose()


async def test_cancellation_during_insert_rolls_back_before_releasing_writer(
    tmp_path: Path
) -> None:
    """Cancel while SQLite is running the last INSERT, before the commit starts."""
    path = tmp_path / "cancel-active.db"
    audit = AuditLogger(path)
    await audit.verify_chain()
    loop = asyncio.get_running_loop()
    inserted = asyncio.Event()
    resume = threading.Event()

    def pause(conn, cursor, sql, *args):
        if sql.startswith("INSERT INTO audit") and conn.engine.url.database == str(path):
            loop.call_soon_threadsafe(inserted.set)
            assert resume.wait(5)

    event.listen(Engine, "after_cursor_execute", pause)
    entry = {"action": "checkout.execute", "outcome": "refusal"}
    task = asyncio.create_task(audit.log_entry(entry))
    try:
        await asyncio.wait_for(inserted.wait(), 5)
        # A second cancellation while the worker drains must not release the slot.
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await audit.get_full_chain() == []
        await asyncio.wait_for(audit.log_entry(entry), 5)
        assert len(await audit.get_full_chain()) == 1 and await audit.verify_chain()
    finally:
        resume.set()
        event.remove(Engine, "after_cursor_execute", pause)
        await audit.engine.dispose()


async def test_database_does_not_queue_behind_provider_threads(tmp_path: Path) -> None:
    """The SDK can occupy every thread in the loop's default executor."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    occupied = asyncio.Event()
    release = threading.Event()

    def provider_call() -> None:
        loop.call_soon_threadsafe(occupied.set)
        assert release.wait(10)

    audit = AuditLogger(tmp_path / "busy.db")
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(asyncio.to_thread(provider_call))
            await asyncio.wait_for(occupied.wait(), 5)
            entry = {"action": "checkout.execute", "outcome": "refusal"}
            write = tasks.create_task(audit.log_entry(entry))
            try:
                done, _ = await asyncio.wait({write}, timeout=5)
                assert write in done
            finally:
                release.set()
        assert len(await audit.get_full_chain()) == 1
    finally:
        release.set()
        await audit.engine.dispose()
