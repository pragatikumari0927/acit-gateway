"""Crash and storage faults against signed requests on disposable SQLite files."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import sqlite3
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import closing, contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import Engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from src.benchmark import SignedRequest, _prepare, _setup
from src.demo import configure_offline, simulate_payment
from src.offline import OfflineOrders, offline_client

pytestmark = pytest.mark.asyncio
MID = "recovery"
ORDER = f"order_{MID}"
RECONCILE = f"/v1/mandates/{MID}/reconcile"


class Provider(OfflineOrders):
    """Retain the order across process death, including a search with no match."""

    def send(self, request: Any, **kwargs: Any) -> httpx.Response:
        """Serve receipt searches from the parent without simulating a lost POST twice."""
        if request.method == "GET":
            if not self.orders:
                assert request.url.startswith("https://api.razorpay.com/v1/orders?")
                self.calls.append("GET")
                return httpx.Response(200, json={"entity": "collection", "count": 0, "items": []})
            self.lost_receipt = MID
        return super().send(request, **kwargs)


class Scenario(NamedTuple):
    database: Path
    provider: OfflineOrders
    request: SignedRequest


@pytest_asyncio.fixture
async def scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Scenario]:
    from src.api import dependencies as deps
    from src.config import settings

    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_offline")
    for dependency in (deps.get_engine, deps.get_audit, deps.get_vault, deps.get_idempotency):
        dependency.cache_clear()
    database = tmp_path / "gateway.db"
    provider = Provider()
    deps.get_razorpay_client.cache_clear()
    try:
        async with offline_client(database, provider) as client:
            key, offer = await _setup(client)
            _, request = await _prepare(client, MID, key, offer)
        yield Scenario(database, provider, request)
    finally:
        deps.get_razorpay_client.cache_clear()


async def _audit(client: httpx.AsyncClient) -> list[tuple[str, str]]:
    result = await client.get("/v1/audit", params={"mandate_id": MID})
    result.raise_for_status()
    assert result.json()["chain_ok"] is True
    return [(row["action"], row["outcome"]) for row in result.json()["entries"]]


async def _check_payment(client: httpx.AsyncClient, database: Path, *, captured: bool) -> None:
    state = (await client.get(f"/v1/mandates/{MID}")).raise_for_status().json()
    assert state["payment_status"] == ("captured" if captured else None)
    assert state["last_payment_id"] == (f"pay_{ORDER}_captured" if captured else None)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        claims = db.execute("SELECT event_id FROM idempotency_keys").fetchall()
        assert claims == ([(f"razorpay:evt_{ORDER}_captured",)] if captured else [])


async def _redeliver(
    client: httpx.AsyncClient, request: SignedRequest, *, committed: bool = False
) -> None:
    first = await simulate_payment(client, ORDER, request.amount_paise, "captured")
    assert first == ("already_processed" if committed else "applied")
    duplicate = await simulate_payment(client, ORDER, request.amount_paise, "captured")
    assert duplicate == "already_processed"


@contextmanager
def _storage_fault(database: Path, code: int) -> Iterator[None]:
    """Force an actual SQLite error without filling a disk or waiting 30 seconds."""
    errors: list[int] = []

    def configure(conn: Any, cursor: Any, sql: str, *args: Any) -> None:
        if conn.engine.url.database == str(database) and isinstance(cursor, sqlite3.Cursor):
            if code == sqlite3.SQLITE_BUSY:
                cursor.execute("PRAGMA busy_timeout=0").fetchone()
            elif sql.startswith("INSERT INTO audit"):
                # SQLite clamps the limit to the current size on this connection.
                cursor.execute("PRAGMA max_page_count=1").fetchone()

    def observe(context: Any) -> None:
        if context.engine is not None and context.engine.url.database == str(database):
            errors.append(context.original_exception.sqlite_errorcode)

    with closing(sqlite3.connect(database)) as db:
        if code == sqlite3.SQLITE_BUSY:
            db.execute("BEGIN IMMEDIATE")
        else:
            db.execute("CREATE TABLE spill(payload BLOB)")
            db.execute(
                """CREATE TRIGGER exhaust AFTER INSERT ON audit BEGIN
                          INSERT INTO spill VALUES (zeroblob(131072)); END"""
            )
        event.listen(Engine, "before_cursor_execute", configure)
        event.listen(Engine, "handle_error", observe)
        try:
            yield
        finally:
            event.remove(Engine, "handle_error", observe)
            event.remove(Engine, "before_cursor_execute", configure)
            if code == sqlite3.SQLITE_FULL:
                db.execute("DROP TRIGGER exhaust")
                db.execute("DROP TABLE spill")
    assert errors == [code]


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL], ids=["busy", "full"])
@pytest.mark.parametrize("capture", [False, True], ids=["checkout", "capture"])
async def test_storage_failure_is_recoverable(scenario: Scenario, code: int, capture: bool) -> None:
    database, provider, request = scenario
    dispatched = capture or code == sqlite3.SQLITE_FULL
    async with offline_client(database, provider) as client:
        if capture:
            assert await request.submit(client) == "allowed"
        with _storage_fault(database, code):
            with pytest.raises(httpx.HTTPStatusError) as error:
                if capture:
                    await simulate_payment(client, ORDER, request.amount_paise, "captured")
                else:
                    await request.submit(client)
        response = error.value.response
        assert response.status_code == 503
        assert response.json() == {"detail": "storage_unavailable"}
        assert "retry-after" not in response.headers
        assert provider.calls == (["POST"] if dispatched else [])

    async with offline_client(database, provider) as client:
        await _check_payment(client, database, captured=False)
        assert await _audit(client) == ([("checkout.execute", "ok")] if capture else [])
        if not dispatched:
            assert await request.submit(client) == "allowed"
        elif not capture:
            assert (await client.post(RECONCILE)).json()["status"] == "reconciled"
        await _redeliver(client, request)
        await _check_payment(client, database, captured=True)
        recovered = dispatched and not capture
        action = "checkout.reconcile" if recovered else "checkout.execute"
        assert await _audit(client) == [(action, "ok"), ("webhook.apply", "captured")]
        assert provider.calls == (["POST", "GET", "GET"] if recovered else ["POST"])


async def test_unrelated_database_error_is_not_transient(scenario: Scenario) -> None:
    """A schema defect must still surface as an unhandled error."""
    database, provider, request = scenario
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            """CREATE TRIGGER broken BEFORE INSERT ON checkout_orders BEGIN
                      INSERT INTO missing_table VALUES (1); END"""
        )
    async with offline_client(database, provider) as client:
        with pytest.raises(OperationalError) as error:
            await request.submit(client)
        assert error.value.orig.sqlite_errorcode == sqlite3.SQLITE_ERROR
        assert provider.calls == []


def _gateway(
    channel: Connection,
    database: Path,
    request: SignedRequest,
    secret: str,
    point: str,
    capture: bool,
) -> None:
    """Run only in a spawned child. Wait for the parent at the selected boundary."""

    def offline(name: str, args: tuple[Any, ...]) -> None:
        if name in ("socket.connect", "socket.getaddrinfo"):
            raise AssertionError("unexpected network access")

    sys.addaudithook(offline)
    configure_offline(str(database.parent))
    os.environ["RAZORPAY_WEBHOOK_SECRET"] = secret

    def checkpoint(name: str) -> None:
        if point == name:
            channel.send(name)
            channel.recv()  # Parent kills this process. No timeout-based ordering.

    class RemoteOrders(OfflineOrders):
        def send(self, prepared: Any, **kwargs: Any) -> httpx.Response:
            # Forward the SDK request without credentials. The parent owns provider state.
            channel.send((prepared.method, prepared.url, prepared.body))
            reply = channel.recv()
            checkpoint("accepted")
            return httpx.Response(200, json=reply)

    writes = {
        "INSERT INTO checkout_attempts": "reservation",
        "INSERT INTO idempotency_keys": "claim",
        "UPDATE mandates": "payment",
        "INSERT INTO audit": "audit",
    }
    last_write = ""

    @event.listens_for(Engine, "after_cursor_execute")
    def after_sql(conn: Any, cursor: Any, sql: str, *args: Any) -> None:
        nonlocal last_write
        for prefix, name in writes.items():
            if sql.startswith(prefix):
                last_write = name
                checkpoint(name)

    @event.listens_for(Session, "after_commit")
    def committed(session: Session) -> None:
        checkpoint(f"{last_write}_committed")

    async def run() -> None:
        async with offline_client(database, RemoteOrders()) as client:
            if capture:
                await simulate_payment(client, ORDER, request.amount_paise, "captured")
            else:
                await request.submit(client)

    asyncio.run(run())
    raise AssertionError(f"Missed crash point {point}")


def _kill_at(scenario: Scenario, point: str, *, capture: bool = False) -> None:
    from src.config import settings

    database, provider, request = scenario
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(
        target=_gateway,
        args=(child, database, request, settings.RAZORPAY_WEBHOOK_SECRET, point, capture),
    )
    with parent, child:
        worker.start()
        child.close()
        try:
            assert parent.poll(30), f"Worker stalled before {point}"
            message = parent.recv()
            if isinstance(message, tuple):
                method, url, body = message
                assert method == "POST" and not capture
                reply = provider.send(SimpleNamespace(method=method, url=url, body=body))
                parent.send(reply.json())
                assert parent.poll(30), f"Worker stalled after dispatch before {point}"
                message = parent.recv()
            assert message == point
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join(timeout=10)
        assert not worker.is_alive()
        if os.name == "posix":
            assert worker.exitcode == -signal.SIGKILL
        else:
            assert worker.exitcode != 0
        worker.close()


@pytest.mark.parametrize("point", ["reservation", "reservation_committed"])
async def test_crash_before_dispatch(scenario: Scenario, point: str) -> None:
    database, provider, request = scenario
    _kill_at(scenario, point)
    assert provider.calls == []
    async with offline_client(database, provider) as client:
        await _check_payment(client, database, captured=False)
        assert await _audit(client) == []
        result = await client.post(RECONCILE)
        if point == "reservation":
            assert result.status_code == 404 and result.json()["detail"] == "reservation_not_found"
            assert await request.submit(client) == "allowed"
            assert provider.calls == ["POST"]
            assert await _audit(client) == [("checkout.execute", "ok")]
        else:
            # A saved attempt cannot distinguish a missed send from a lost response.
            assert result.status_code == 409 and result.json()["detail"] == "order_not_found"
            assert await request.submit(client) == "order_already_requested"
            assert provider.calls == ["GET"]
            assert await _audit(client) == [
                ("checkout.reconcile", "refusal"),
                ("checkout.execute", "refusal"),
            ]


@pytest.mark.parametrize("point", ["accepted", "audit", "audit_committed"])
async def test_crash_after_provider_acceptance(scenario: Scenario, point: str) -> None:
    database, provider, request = scenario
    _kill_at(scenario, point)
    assert provider.calls == ["POST"]
    async with offline_client(database, provider) as client:
        await _check_payment(client, database, captured=False)
        saved = point == "audit_committed"
        assert await _audit(client) == ([("checkout.execute", "ok")] if saved else [])
        assert await request.submit(client) == "order_already_requested"
        if not saved:
            assert (
                await simulate_payment(client, ORDER, request.amount_paise, "captured")
                == "order_pending"
            )
        result = await client.post(RECONCILE)
        assert result.json()["status"] == ("already_recorded" if saved else "reconciled")
        assert result.json()["order_id"] == ORDER
        assert (await client.post(RECONCILE)).json()["status"] == "already_recorded"
        await _redeliver(client, request)
        assert provider.calls == (["POST"] if saved else ["POST", "GET", "GET"])
        decisions = [("checkout.execute", "refusal")]
        if saved:
            decisions.insert(0, ("checkout.execute", "ok"))
        else:
            decisions.append(("checkout.reconcile", "ok"))
        assert await _audit(client) == decisions + [("webhook.apply", "captured")]
        await _check_payment(client, database, captured=True)


@pytest.mark.parametrize("point", ["claim", "payment", "audit", "audit_committed"])
async def test_crash_during_capture(scenario: Scenario, point: str) -> None:
    database, provider, request = scenario
    async with offline_client(database, provider) as client:
        assert await request.submit(client) == "allowed"
    _kill_at(scenario, point, capture=True)
    saved = point == "audit_committed"
    async with offline_client(database, provider) as client:
        await _check_payment(client, database, captured=saved)
        checkout = [("checkout.execute", "ok")]
        paid = checkout + [("webhook.apply", "captured")]
        assert await _audit(client) == (paid if saved else checkout)
        await _redeliver(client, request, committed=saved)
        assert await _audit(client) == paid
        assert provider.calls == ["POST"]
        await _check_payment(client, database, captured=True)
