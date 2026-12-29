"""Live PostgreSQL checks. Each test owns a new database on an explicit test server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
import os

import pytest
import pytest_asyncio

from src.db.core import make_engine
from src.db.testing import temporary_postgres
from src.migrate import migrate
from src.models import Mandate, Protocol
from src.services.audit import AuditLogger
from src.services.idempotency import IdempotencyStore
from src.services.vault import Reservation, Vault, VaultError
from src.services.webhook_apply import apply_verified_event

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("ACIT_TEST_POSTGRES_URL"), reason="Needs test PostgreSQL"),
]


@pytest_asyncio.fixture
async def database() -> AsyncIterator[str]:
    async with temporary_postgres() as url:
        yield url


def authority(mid: str = "m") -> Mandate:
    return Mandate(
        agent_id="a",
        mandate_id=mid,
        protocol=Protocol.AP2,
        max_amount_paise=3000000000,
        sku_allowlist=["sku"],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


async def test_explicit_migration_concurrent_install_and_reopen(database: str) -> None:
    engine = make_engine(database.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        vault = Vault(database, engine=engine)
        with pytest.raises(ValueError, match="src.migrate"):
            await vault.has_agent("a")
        await asyncio.gather(migrate(database), migrate(database))
        await vault.register_agent("a", "pub")
        await vault.store_mandate(authority())
        saved = await vault.reserve_order(await vault.get_mandate("m"), 3000000000)
        await migrate(database)
        await engine.dispose()
        assert await Vault(database, engine=engine).get_reservation("m") == saved
    finally:
        await engine.dispose()


async def test_independent_writers_and_one_chain_across_pools(database: str) -> None:
    await migrate(database)
    first, second = make_engine(database), make_engine(database)
    try:
        store = IdempotencyStore(database, engine=first)
        async with store.claim("held"):
            async with asyncio.timeout(5):
                assert await store.mark("independent")
        logs = [AuditLogger(database, engine=e) for e in (first, second)]
        entry = {"action": "append", "outcome": "ok", "timestamp": "tied"}
        ids = await asyncio.gather(*(logs[i % 2].log_entry(entry) for i in range(48)))
        rows = await logs[0].get_full_chain()
        assert len(rows) == len(ids) and {r.entry_id for r in rows} == set(ids)
        assert await logs[1].verify_chain()
    finally:
        await first.dispose()
        await second.dispose()


async def test_capture_is_terminal_and_claim_rolls_back_with_audit(
    database: str, monkeypatch
) -> None:
    await migrate(database)
    engines = [make_engine(database), make_engine(database)]
    vaults = [Vault(database, engine=e) for e in engines]
    stores = [IdempotencyStore(database, engine=e) for e in engines]
    logs = [AuditLogger(database, engine=e) for e in engines]
    mandate = authority()
    amount = mandate.max_amount_paise

    async def apply(i: int, status: str, key: str) -> dict[str, str]:
        entity = {"order_id": "ord", "id": key, "amount": amount, "currency": "INR"}
        payload = {"event": f"payment.{status}", "payload": {"payment": {"entity": entity}}}
        return await apply_verified_event(
            event_id=key,
            payload=payload,
            vault=vaults[i],
            store=stores[i],
            audit=logs[i],
        )

    try:
        vault = vaults[0]
        await vault.register_agent("a", "pub")
        await vault.store_mandate(mandate)
        reservations = await asyncio.gather(
            *(v.reserve_order(mandate, amount) for v in vaults), return_exceptions=True
        )
        assert sum(isinstance(r, Reservation) for r in reservations) == 1
        assert [r.reason_code for r in reservations if isinstance(r, VaultError)] == [
            "order_already_requested"
        ]
        assert (await apply(1, "captured", "cap"))["status"] == "retry"
        await vault.record_order("m", "ord")

        def fail(*args: object) -> None:
            raise RuntimeError("lost audit")

        with monkeypatch.context() as patch:
            patch.setattr(logs[0], "append_to", fail)
            with pytest.raises(RuntimeError, match="lost audit"):
                await apply(0, "captured", "cap")
        assert not await stores[1].seen("cap")
        assert (await vaults[1].get_mandate("m")).payment_status is None

        results = await asyncio.gather(
            apply(0, "captured", "cap"),
            apply(1, "captured", "cap"),
            *(apply(i % 2, "failed", f"fail{i}") for i in range(12)),
        )
        assert sorted(r["status"] for r in results[:2]) == ["already_processed", "applied"]
        final = await vault.get_mandate("m")
        assert final.payment_status == "captured" and final.last_payment_id == "cap"
        events = await logs[1].get_full_chain()
        failures = results[2:]
        assert all(
            r in ({"status": "applied"}, {"status": "not_applied", "reason": "already_captured"})
            for r in failures
        )
        assert [row.outcome for row in events[:-1]] == ["failed"] * failures.count(
            {"status": "applied"}
        )
        assert events[-1].outcome == "captured" and await logs[0].verify_chain()
    finally:
        for engine in engines:
            await engine.dispose()


async def test_verified_cutover_preserves_all_state_and_refuses_reimport(database, tmp_path):
    from src.backup import create

    path = tmp_path / "live.db"
    source = Vault(path)
    audit = AuditLogger(path, engine=source.engine)
    store = IdempotencyStore(path, engine=source.engine)
    try:
        await source.register_agent("a", "pub")
        for mid in ["paid", "pending"]:
            mandate = authority(mid)
            await source.store_mandate(mandate)
            await source.reserve_order(mandate, mandate.max_amount_paise)
        await source.record_order("paid", "ord")
        async with store.claim("applied") as session:
            await source.apply_payment_update(session, "ord", 3000000000, "INR", "captured", "pay")
            await audit.log_entry(
                {"action": "webhook.apply", "outcome": "captured"}, session=session
            )
        await audit.log_entry({"action": "deny", "outcome": "ok", "timestamp": "1900"})
        await source.add_to_denylist("denied")
        before = await audit.get_full_chain()
        pending = await source.get_reservation("pending")
        receipt = create(path, tmp_path)
    finally:
        await source.engine.dispose()

    snapshot = tmp_path / receipt.file
    with pytest.raises(ValueError, match="digest"):
        await migrate(database, snapshot, "f" * 64)
    await migrate(database, snapshot, receipt.sha256)
    dest = Vault(database)
    try:
        assert await dest.has_agent("a") and await dest.is_denied("denied")
        assert await dest.get_reservation("pending") == pending
        assert (await dest.get_mandate("paid")).last_payment_id == "pay"
        assert not await IdempotencyStore(database, engine=dest.engine).mark("applied")
        log = AuditLogger(database, engine=dest.engine)
        assert await log.get_full_chain() == before
        with pytest.raises(ValueError, match="empty"):
            await migrate(database, snapshot, receipt.sha256)
        await dest.record_order("pending", "recovered")
        await log.log_entry({"action": "checkout.reconcile", "outcome": "ok"})
        assert len(await log.get_full_chain()) == 3 and await log.verify_chain()
    finally:
        await dest.engine.dispose()


async def test_failed_copy_leaves_target_empty(database, tmp_path):
    from sqlalchemy.exc import DBAPIError
    from src.backup import create

    path = tmp_path / "live.db"
    source = Vault(path)
    try:
        await source.register_agent("must-rollback", "pub")
        # SQLite accepts an embedded NUL, PostgreSQL text does not.
        await source.add_to_denylist("incompatible\x00value")
        receipt = create(path, tmp_path)
    finally:
        await source.engine.dispose()
    await migrate(database)
    with pytest.raises(DBAPIError):
        await migrate(database, tmp_path / receipt.file, receipt.sha256)
    dest = Vault(database)
    try:
        assert not await dest.has_agent("must-rollback")
    finally:
        await dest.engine.dispose()


async def test_comparison_is_isolated_and_measures_both_engines(tmp_path):
    import json
    import subprocess
    import sys

    operator = tmp_path / "operator.db"
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "src.benchmark",
            "--compare-postgres",
            "--requests",
            "6",
            "--concurrency",
            "1",
            "4",
            "--burst",
            "8",
            "--json",
        ],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{operator}"},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert os.environ["ACIT_TEST_POSTGRES_URL"] not in result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert not operator.exists()
    reports = json.loads(result.stdout)
    assert set(reports) == {"sqlite", "postgresql"}
    assert reports["sqlite"]["stress"] == reports["postgresql"]["stress"]
    for backend, report in reports.items():
        assert report["environment"]["backend"] == backend
        assert report["environment"][backend]
        assert [p["concurrency"] for p in report["profiles"]] == [1, 4]
        assert report["stress"]["audit_events"] == 19
        for profile in report["profiles"]:
            assert profile["chain_ok"] and profile["provider_posts"] == 7
            for timing in profile["metrics"].values():
                assert len(timing["samples_ns"]) == 6
                assert timing["peak_in_flight"] == profile["concurrency"]


@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE audit DROP COLUMN rowid",
        "ALTER TABLE checkout_orders ALTER COLUMN amount_paise TYPE INTEGER",
        "ALTER TABLE checkout_orders DROP CONSTRAINT checkout_orders_order_id_key",
    ],
)
async def test_damaged_postgres_revision_fails_closed(database: str, damage: str) -> None:
    await migrate(database)
    vault = Vault(database)
    try:
        async with vault.engine.begin() as conn:
            await conn.exec_driver_sql(damage)
        with pytest.raises(ValueError, match="schema"):
            await vault.has_agent("a")
        with pytest.raises(ValueError, match="schema"):
            await migrate(database)
    finally:
        await vault.engine.dispose()


async def wait_for_blocked_writer(holder) -> None:
    """Confirm overlap at the server without making assumptions about scheduling."""
    from sqlalchemy import text

    blocked = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )
    async with asyncio.timeout(5):
        while not await holder.scalar(blocked):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("change", ["revoked", "denied"])
async def test_reservation_rechecks_after_concurrent_denial(database: str, change: str) -> None:
    await migrate(database)
    vault = Vault(database)
    mandate = authority()
    try:
        await vault.register_agent("a", "pub")
        await vault.store_mandate(mandate)
        async with vault.engine.begin() as holder:
            if change == "revoked":
                await holder.exec_driver_sql("UPDATE mandates SET revoked=1 WHERE mandate_id='m'")
            else:
                await holder.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(17491003, hashtext('a'))"
                )
                await holder.exec_driver_sql("INSERT INTO denylist VALUES ('a', 'now')")
            pending = asyncio.create_task(vault.reserve_order(mandate, 100))
            await wait_for_blocked_writer(holder)
        with pytest.raises(VaultError, match="mandate_invalid"):
            await pending
        assert await vault.get_reservation("m") is None
    finally:
        await vault.engine.dispose()


async def test_failure_waits_for_uncommitted_capture(database: str) -> None:
    await migrate(database)
    vault = Vault(database)
    store = IdempotencyStore(database, engine=vault.engine)
    log = AuditLogger(database, engine=vault.engine)
    mandate = authority()
    try:
        await vault.register_agent("a", "pub")
        await vault.store_mandate(mandate)
        await vault.reserve_order(mandate, 100)
        await vault.record_order("m", "ord")
        entity = {"order_id": "ord", "id": "late", "amount": 100, "currency": "INR"}
        async with store.claim("winner") as session:
            assert session is not None
            await vault.apply_payment_update(session, "ord", 100, "INR", "captured", "win")
            await session.flush()
            await log.log_entry({"action": "webhook.apply", "outcome": "captured"}, session=session)
            competing = asyncio.create_task(
                apply_verified_event(
                    event_id="different",
                    store=store,
                    audit=log,
                    vault=vault,
                    payload={"event": "payment.failed", "payload": {"payment": {"entity": entity}}},
                )
            )
            await wait_for_blocked_writer(session)
        assert await competing == {"status": "not_applied", "reason": "already_captured"}
        assert (await vault.get_mandate("m")).last_payment_id == "win"
        assert [r.outcome for r in await log.get_full_chain()] == ["captured"]
    finally:
        await vault.engine.dispose()


async def test_blocked_audit_returns_503_then_redelivers_once(database, monkeypatch):
    import httpx
    from src.api import dependencies as deps
    from src.benchmark import _prepare, _setup
    from src.config import settings
    from src.demo import simulate_payment
    from src.offline import OfflineOrders, offline_client

    await migrate(database)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_offline")
    for dependency in (
        deps.get_engine,
        deps.get_vault,
        deps.get_idempotency,
        deps.get_audit,
        deps.get_razorpay_client,
    ):
        dependency.cache_clear()
    provider = OfflineOrders()
    try:
        async with offline_client(database, provider) as client:
            key, offer = await _setup(client)
            _, case = await _prepare(client, "held", key, offer)
            assert await case.submit(client) == "allowed"
            async with deps.get_engine().begin() as conn:
                await conn.exec_driver_sql("SELECT pg_advisory_xact_lock(17491001)")
                with pytest.raises(httpx.HTTPStatusError) as error:
                    await simulate_payment(client, "order_held", case.amount_paise, "captured")
                assert error.value.response.status_code == 503
                assert error.value.response.json() == {"detail": "storage_unavailable"}
            assert (await deps.get_vault().get_mandate("held")).payment_status is None
            for expected in ("applied", "already_processed"):
                assert (
                    await simulate_payment(client, "order_held", case.amount_paise, "captured")
                    == expected
                )
            assert provider.calls == ["POST"]
            assert len(await deps.get_audit().get_full_chain()) == 2
            assert await deps.get_audit().verify_chain()
    finally:
        deps.get_razorpay_client.cache_clear()


async def test_live_backup_pins_one_snapshot_before_concurrent_commit(database, tmp_path):
    import sqlite3
    from contextlib import closing
    from src.backup import create_postgres, verify

    await migrate(database)
    engine = make_engine(database)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO agents SELECT 'agent-' || n, 'key', 'now' FROM generate_series(1,1003) n"
            )
        async with engine.begin() as holder:
            await holder.exec_driver_sql("LOCK TABLE denylist IN ACCESS EXCLUSIVE MODE")
            await holder.exec_driver_sql("INSERT INTO agents VALUES ('during', 'key', 'now')")
            await holder.exec_driver_sql("INSERT INTO denylist VALUES ('during', 'now')")
            task = asyncio.create_task(create_postgres(database, tmp_path))
            await wait_for_blocked_writer(holder)
        first = await task
        second = await create_postgres(database, tmp_path)
        for receipt, count in ((first, 0), (second, 1)):
            path = tmp_path / receipt.file
            assert path.stat().st_mode & 0o077 == 0
            assert verify(path, receipt.sha256) == receipt
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT count(*) FROM agents").fetchone() == (1003 + count,)
                assert db.execute("SELECT count(*) FROM denylist").fetchone() == (count,)
                assert db.execute("SELECT revision FROM acit_schema").fetchone() == (2,)
    finally:
        await engine.dispose()


async def test_postgres_backup_cli_rejects_bad_chain_without_publishing(database, tmp_path):
    import json
    import subprocess
    import sys

    from src.backup import verify

    def backup():
        result = subprocess.run(
            [sys.executable, "-m", "src.backup", "create-postgres", str(tmp_path)],
            env={"DATABASE_URL": database, "PYTHON_DOTENV_DISABLED": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert database not in result.stdout + result.stderr
        assert "Traceback" not in result.stderr
        return result

    missing = await asyncio.to_thread(backup)
    assert missing.returncode and not list(tmp_path.iterdir())
    await migrate(database)
    log = AuditLogger(database)
    try:
        for stamp in ("2000", "1900", "1900"):
            await log.log_entry({"action": "replay", "outcome": "ok", "timestamp": stamp})
        saved = await asyncio.to_thread(backup)
        assert saved.returncode == 0, saved.stderr
        receipt = json.loads(saved.stdout)
        path = tmp_path / receipt["file"]
        assert verify(path, receipt["sha256"]).audit_events == 3
        async with log.engine.begin() as conn:
            await conn.exec_driver_sql("UPDATE audit SET outcome='changed' WHERE rowid=1")
        broken = await asyncio.to_thread(backup)
        assert broken.returncode and not broken.stdout
        assert list(tmp_path.iterdir()) == [path]
        assert verify(path, receipt["sha256"]).audit_events == 3
    finally:
        await log.engine.dispose()


async def test_postgres_loss_and_redelivery_drill(tmp_path):
    import json
    import subprocess
    import sys

    operator = tmp_path / "operator.db"
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "src.recovery_drill", "--postgres"],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{operator}"},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert os.environ["ACIT_TEST_POSTGRES_URL"] not in result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert not operator.exists()
    report = json.loads(result.stdout)
    assert report["backend"] == "postgresql"
    assert report["snapshot_events"] == 3 and report["final_events"] == 6
    assert report["provider_posts"] == report["provider_gets"] == 2
    assert report["corruption_rejected"] and report["chain_ok"]
    assert report["backup_ms"] > 0 and 0 < report["restore_ms"] < report["recovery_ms"]
