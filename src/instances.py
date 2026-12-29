"""Race independent Gateway processes against a disposable PostgreSQL database."""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from multiprocessing.connection import Connection
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from src.benchmark import SignedRequest, _audit, _prepare, _setup, _verify_payment
from src.db.testing import temporary_postgres
from src.demo import configure_offline, require, simulate_payment
from src.migrate import migrate
from src.offline import OfflineOrders, offline_client


class _RemoteOrders(OfflineOrders):
    """Forward SDK calls to the parent's shared simulator, excluding credentials."""

    def __init__(self, channel: Connection) -> None:
        super().__init__()
        self.channel = channel

    def send(self, request: Any, **kwargs: Any) -> httpx.Response:
        with self._lock:
            self.channel.send((request.method, request.url, request.body))
            reply = self.channel.recv()
        if reply is None:
            raise TimeoutError("Simulated loss after provider acceptance")
        return httpx.Response(200, json=reply)


async def _pool_pids(engine: AsyncEngine) -> set[int]:
    """Identify each live connection so the coordinator can prove overlap across pools."""
    pool = engine.sync_engine.pool
    if not isinstance(pool, AsyncAdaptedQueuePool):
        raise RuntimeError("Expected a pooled PostgreSQL engine")
    async with AsyncExitStack() as stack:
        pids = set()
        for _ in range(pool.size()):
            conn = await stack.enter_async_context(engine.connect())
            pids.add((await conn.exec_driver_sql("SELECT pg_backend_pid()")).scalar_one())
    return pids


async def _submit(client: httpx.AsyncClient, request: SignedRequest, operation: str) -> str:
    if operation == "checkout":
        return await request.submit(client)
    mid = request.mandate_id
    if operation == "capture":
        return await simulate_payment(client, f"order_{mid}", request.amount_paise, "captured")
    require(operation == "reconcile", "Unknown operation")
    response = await client.post(f"/v1/mandates/{mid}/reconcile")
    body = response.raise_for_status().json()
    require(body["order_id"] == f"order_{mid}" and body["mandate_id"] == mid, "Wrong recovery")
    return str(body["status"])


async def _serve(channel: Connection, database: str, copies: int) -> None:
    from src.api.dependencies import get_audit, get_engine, get_idempotency, get_vault

    async with offline_client(database, _RemoteOrders(channel)) as client:
        # Finish cold schema checks before the coordinator takes any locks.
        await get_vault().has_agent("warmup")
        await get_idempotency().seen("warmup")
        require(await get_audit().verify_chain(), "Invalid initial Audit")
        channel.send(await _pool_pids(get_engine()))
        while command := channel.recv():
            request, operation = command
            results = await asyncio.gather(
                *(_submit(client, request, operation) for _ in range(copies))
            )
            channel.send(Counter(results))


def _worker(channel: Connection, database: str, copies: int, secret: str) -> None:
    with channel, TemporaryDirectory() as work:
        configure_offline(work)
        os.environ["RAZORPAY_WEBHOOK_SECRET"] = secret
        try:
            asyncio.run(_serve(channel, database, copies))
        except Exception as exc:
            raise SystemExit(f"Gateway worker failed ({type(exc).__name__})") from None


async def _receive(channel: Connection) -> Any:
    while not channel.poll():
        await asyncio.sleep(0.005)
    return channel.recv()


@asynccontextmanager
async def _workers(
    database: str, count: int, copies: int
) -> AsyncIterator[dict[Connection, set[int]]]:
    from src.config import settings

    context = multiprocessing.get_context("spawn")
    channels = []
    workers = []
    try:
        for _ in range(count):
            parent, child = context.Pipe()
            channels.append(parent)
            with child:
                process = context.Process(
                    target=_worker, args=(child, database, copies, settings.RAZORPAY_WEBHOOK_SECRET)
                )
                process.start()
                workers.append(process)
        async with asyncio.timeout(90):
            pools = {channel: await _receive(channel) for channel in channels}
        unique = set().union(*pools.values())
        require(all(pools.values()) and len(unique) == sum(map(len, pools.values())), "Shared pool")
        yield pools
        for channel in channels:
            channel.send(None)
        for worker in workers:
            worker.join(timeout=10)
            require(worker.exitcode == 0, "Gateway did not shut down cleanly")
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(timeout=10)
            worker.close()
        for channel in channels:
            channel.close()


async def _results(channel: Connection, provider: OfflineOrders) -> Counter[str]:
    while True:
        message = await _receive(channel)
        if isinstance(message, Counter):
            return message
        method, url, body = message
        try:
            reply = provider.send(SimpleNamespace(method=method, url=url, body=body))
        except TimeoutError:
            channel.send(None)
        else:
            channel.send(reply.json())


async def _race(
    pools: dict[Connection, set[int]],
    provider: OfflineOrders,
    request: SignedRequest,
    operation: str,
    blocked: dict[str, int],
) -> Counter[str]:
    from src.api.dependencies import get_engine

    # SHARE admits ordinary reads but blocks each INSERT or UPDATE. Release
    # only when at least one backend from every process is waiting on us.
    async with asyncio.timeout(60), asyncio.TaskGroup() as group:
        async with get_engine().begin() as gate:
            if operation == "capture":
                await gate.exec_driver_sql("LOCK TABLE idempotency_keys IN SHARE MODE")
            else:
                await gate.exec_driver_sql("LOCK TABLE checkout_orders IN SHARE MODE")
            tasks = []
            for channel in pools:
                channel.send((request, operation))
                tasks.append(group.create_task(_results(channel, provider)))
            async with asyncio.timeout(4):
                while True:
                    result = await gate.exec_driver_sql(
                        "SELECT pid FROM pg_locks WHERE NOT granted AND locktype = 'relation' "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    waiting = set(result.scalars())
                    overlap = sum(bool(pids & waiting) for pids in pools.values())
                    if overlap == len(pools):
                        blocked[f"{request.mandate_id}.{operation}"] = overlap
                        break
                    await asyncio.sleep(0.01)
    return sum((task.result() for task in tasks), Counter())


async def _exercise(database: str, instances: int, copies: int) -> dict[str, Any]:
    """Verify duplicate protection, lost replies, replay and one global Audit chain."""
    await migrate(database)
    provider = OfflineOrders(lost_receipt="lost_reply")
    total = instances * copies
    blocked: dict[str, int] = {}
    report: dict[str, Any] = {
        "instances": instances,
        "copies_per_instance": copies,
        "provider": "simulated",
        "backend": "postgresql",
        "blocked_instances": blocked,
    }
    expected = {}
    async with offline_client(database, provider) as client:
        key, offer = await _setup(client)
        async with _workers(database, instances, copies) as pools:
            for mid in ("normal", "lost_reply"):
                _, request = await _prepare(client, mid, key, offer)
                lost = mid == "lost_reply"
                before = len(provider.calls)
                winner = "executor_failure" if lost else "allowed"
                actions = Counter(
                    {
                        "checkout.execute/order_already_requested": total - 1,
                        "webhook.apply/captured": 1,
                    }
                )
                actions["checkout.execute/executor_failure" if lost else "checkout.execute/ok"] += 1
                orders = await _race(pools, provider, request, "checkout", blocked)
                require(
                    orders == {winner: 1, "order_already_requested": total - 1}, "Checkout race"
                )
                case: dict[str, Any] = {"checkout": orders}
                if lost:
                    early = await _submit(client, request, "capture")
                    require(early == "order_pending", "Early event consumed")
                    case["early_event"] = early
                    recovery = await _race(pools, provider, request, "reconcile", blocked)
                    require(
                        recovery == {"reconciled": 1, "already_recorded": total - 1},
                        "Recovery race",
                    )
                    case["reconcile"] = recovery
                    actions["checkout.reconcile/ok"] += 1
                await _verify_payment(client, mid, captured=False)
                payments = await _race(pools, provider, request, "capture", blocked)
                require(payments == {"applied": 1, "already_processed": total - 1}, "Capture race")
                await _verify_payment(client, mid, captured=True)
                reads = 2 * instances if lost else 0
                calls = provider.calls[before:]
                require(
                    calls == ["POST"] + ["GET"] * reads and mid in provider.orders,
                    "Unexpected SDK calls",
                )
                report[mid] = {
                    **case,
                    "capture": payments,
                    "payment_status": "captured",
                    "provider_posts": calls.count("POST"),
                    "provider_gets": calls.count("GET"),
                }
                expected[mid] = actions
    # Reopen with a fresh pool after every competing process has exited.
    async with offline_client(database, provider) as reader:
        for mid in expected:
            repeated = await simulate_payment(
                reader, f"order_{mid}", offer.unit_amount_paise, "captured"
            )
            require(repeated == "already_processed", "Payment claim missing after restart")
            report[mid]["replay_after_restart"] = repeated
            await _verify_payment(reader, mid, captured=True)
        events = await _audit(reader, expected, offer.unit_amount_paise)
    return {**report, "audit_events": events, "chain_ok": True}


async def _run(instances: int, copies: int) -> dict[str, Any]:
    async with temporary_postgres() as database:
        return await _exercise(database, instances, copies)


def main() -> None:
    """Run only against a disposable test database with a simulated provider."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instances", type=int, choices=range(2, 5), default=4)
    parser.add_argument("--copies", type=int, default=16, help="Copies per process (1–16)")
    args = parser.parse_args()
    if not 1 <= args.copies <= 16:
        parser.error("Use 1–16 copies per process")
    if not os.getenv("ACIT_TEST_POSTGRES_URL"):
        parser.error("Set ACIT_TEST_POSTGRES_URL to a dedicated PostgreSQL test server")
    with TemporaryDirectory() as work:
        configure_offline(work)
        try:
            result = asyncio.run(_run(args.instances, args.copies))
        except Exception as exc:
            parser.exit(1, f"Multi-instance checks failed ({type(exc).__name__})\n")
        print(json.dumps(result))


if __name__ == "__main__":
    main()
