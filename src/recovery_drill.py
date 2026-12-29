"""Recover two simulated purchases after losing a disposable Gateway database."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import httpx

from src.backup import Receipt, create, create_postgres, restore
from src.benchmark import SignedRequest, _prepare, _setup, _verify_payment
from src.db.testing import temporary_postgres
from src.demo import configure_offline, require, simulate_payment
from src.migrate import migrate
from src.offline import OfflineOrders, offline_client


def _elapsed(start: int) -> float:
    return round((perf_counter_ns() - start) / 1_000_000, 3)


async def _export(client: httpx.AsyncClient) -> list[dict]:
    from src.config import settings

    response = await client.get(
        "/v1/audit/export", headers={"X-API-Key": settings.AUDIT_ADMIN_API_KEY}
    )
    data = response.raise_for_status().json()
    require(data["chain_ok"] is True, "Audit chain failed")
    return list(data["entries"])


@asynccontextmanager
async def _storage(directory: Path, postgres: bool) -> AsyncIterator[Path | str]:
    if postgres:
        async with temporary_postgres() as url:
            yield url
    else:
        with TemporaryDirectory(dir=directory) as work:
            yield Path(work) / "gateway.db"


async def _restore(snapshot: Path, destination: Path | str, sha256: str) -> None:
    if isinstance(destination, Path):
        restore(snapshot, destination, sha256)
    else:
        await migrate(destination, snapshot, sha256)


async def _run(directory: Path, postgres: bool = False) -> dict[str, int | float | str]:
    provider = OfflineOrders(lost_receipt="lost")
    async with _storage(directory, postgres) as source:
        if isinstance(source, str):
            await migrate(source)
        async with offline_client(source, provider) as client:
            key, offer = await _setup(client)
            _, paid = await _prepare(client, "paid", key, offer)
            _, pending = await _prepare(client, "lost", key, offer)
            require(await paid.submit(client) == "allowed", "Checkout failed")
            amount = offer.unit_amount_paise
            result = await simulate_payment(client, "order_paid", amount, "captured")
            require(result == "applied", "First payment failed")
            require(await pending.submit(client) == "executor_failure", "Expected a lost reply")
            original = await _export(client)
            started = perf_counter_ns()
            if isinstance(source, Path):
                receipt = await asyncio.to_thread(create, source, directory)
            else:
                receipt = await create_postgres(source, directory)
            backup_ms = _elapsed(started)
            require(receipt.audit_events == len(original) == 3, "Unexpected snapshot")

    # The original file or PostgreSQL database has already been removed.
    async with _storage(directory, postgres) as destination:
        require(destination != source, "Recovery requires fresh storage")
        return await _recover(
            directory, destination, receipt, provider, pending, original, backup_ms
        )


async def _recover(
    directory: Path,
    destination: Path | str,
    receipt: Receipt,
    provider: OfflineOrders,
    pending: SignedRequest,
    original: list[dict],
    backup_ms: float,
) -> dict[str, int | float | str]:
    amount = pending.amount_paise
    snapshot = directory / receipt.file
    damaged = directory / "damaged.db"
    damaged.write_bytes(snapshot.read_bytes()[:512])
    try:
        await _restore(damaged, destination, receipt.sha256)
    except ValueError:
        if isinstance(destination, Path):
            require(not destination.exists(), "Partial restore published")
    else:
        raise RuntimeError("Truncated backup accepted")

    started = perf_counter_ns()
    await _restore(snapshot, destination, receipt.sha256)
    restore_ms = _elapsed(started)
    async with offline_client(destination, provider) as client:
        require(await _export(client) == original, "Restored Audit differs")
        await _verify_payment(client, "paid", captured=True)
        await _verify_payment(client, "lost", captured=False)
        repeated = await simulate_payment(client, "order_paid", amount, "captured")
        require(repeated == "already_processed", "Payment claim missing")
        require(await pending.submit(client) == "order_already_requested", "Reservation missing")
        early = await simulate_payment(client, "order_lost", amount, "captured")
        require(early == "order_pending", "Unbound capture applied")
        for expected in ("reconciled", "already_recorded"):
            response = await client.post("/v1/mandates/lost/reconcile")
            data = response.raise_for_status().json()
            require(
                data["status"] == expected and data["order_id"] == "order_lost", "Wrong binding"
            )
        for expected in ("applied", "already_processed"):
            result = await simulate_payment(client, "order_lost", amount, "captured")
            require(result == expected, "Unexpected delivery result")
        await _verify_payment(client, "lost", captured=True)
        final = await _export(client)
        appended = [(r["mandate_id"], r["action"], r["outcome"]) for r in final[len(original) :]]
        require(
            final[: len(original)] == original
            and appended
            == [
                ("lost", "checkout.execute", "refusal"),
                ("lost", "checkout.reconcile", "ok"),
                ("lost", "webhook.apply", "captured"),
            ],
            "Unexpected final Audit",
        )
        require(provider.calls == ["POST", "POST", "GET", "GET"], "Unexpected SDK calls")
        return {
            "backend": "sqlite" if isinstance(destination, Path) else "postgresql",
            "backup_ms": backup_ms,
            "restore_ms": restore_ms,
            "recovery_ms": _elapsed(started),
            "snapshot_bytes": receipt.size_bytes,
            "snapshot_events": receipt.audit_events,
            "final_events": len(final),
            "provider_posts": provider.calls.count("POST"),
            "provider_gets": provider.calls.count("GET"),
            "chain_ok": True,
            "corruption_rejected": True,
        }


def main() -> None:
    """Exercise a temporary source and a separate empty recovery target."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true", help="Use ACIT_TEST_POSTGRES_URL")
    args = parser.parse_args()
    if args.postgres and not os.getenv("ACIT_TEST_POSTGRES_URL"):
        parser.error("Set ACIT_TEST_POSTGRES_URL to a dedicated PostgreSQL test server")
    with TemporaryDirectory() as folder:
        configure_offline(folder)
        try:
            report = asyncio.run(_run(Path(folder), args.postgres))
        except Exception as exc:
            if not args.postgres:
                raise
            parser.exit(
                1,
                f"PostgreSQL drill failed ({type(exc).__name__}). Check the test server and access.\n",
            )
        print(json.dumps(report))


if __name__ == "__main__":
    main()
