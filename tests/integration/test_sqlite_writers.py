"""Exercise SQLite writer scheduling through the public storage services."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import event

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
                event.listen(engine.sync_engine, "checkout", count_connections)
                tasks.create_task(append())
                tasks.create_task(deny())
                tasks.create_task(claim())
                await asyncio.gather(*(signal.wait() for signal in entered))
                waiting_checkouts = checkouts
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
    """Concurrent readers should reuse a fixed set of SQLite workers across bursts."""
    vault = Vault(tmp_path / "burst.db")
    opened = 0

    @event.listens_for(vault.engine.sync_engine, "connect")
    def count_new_connections(*args: object) -> None:
        nonlocal opened
        opened += 1

    try:
        await vault.add_to_denylist("blocked")
        for _ in range(2):
            assert all(await asyncio.gather(*(vault.is_denied("blocked") for _ in range(64))))
        assert 1 <= opened <= 5
    finally:
        await vault.engine.dispose()
