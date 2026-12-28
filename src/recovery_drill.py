"""Lose a disposable Gateway database and recover two signed purchases offline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import httpx

from src.backup import create, restore
from src.benchmark import _prepare, _setup, _verify_payment
from src.demo import configure_offline, require, simulate_payment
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


async def _run(directory: Path) -> dict[str, int | float]:
    provider = OfflineOrders(lost_receipt="lost")
    with TemporaryDirectory(dir=directory) as live:
        source = Path(live) / "live.db"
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
            receipt = await asyncio.to_thread(create, source, directory)
            backup_ms = _elapsed(started)
            require(receipt.audit_events == len(original) == 3, "Unexpected snapshot")

    # Only the backup and simulated provider survive disposal of the entire live directory.
    snapshot = directory / receipt.file
    destination = directory / "restored.db"
    damaged = directory / "damaged.db"
    damaged.write_bytes(snapshot.read_bytes()[:512])
    try:
        restore(damaged, destination, receipt.sha256)
    except ValueError:
        require(not destination.exists(), "Partial restore published")
    else:
        raise RuntimeError("Truncated backup accepted")

    started = perf_counter_ns()
    restore(snapshot, destination, receipt.sha256)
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


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        configure_offline(folder)
        print(json.dumps(asyncio.run(_run(Path(folder)))))
