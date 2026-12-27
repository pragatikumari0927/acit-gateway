"""Measure local signed checkout and stress duplicate handling without network I/O."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Any

import httpx

from src.demo import configure_offline, simulate_payment
from src.models import CatalogItem, Mandate, OrderItem, Proposal, Protocol
from src.offline import OfflineOrders, offline_client
from src.utils.crypto import generate_es256_keypair, sign_checkout

_AGENT = "bench-agent"


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


@dataclass
class SignedRequest:
    """A pre-signed Proposal for repeatable submissions to the local app."""

    mandate_id: str
    body: dict[str, Any]
    amount_paise: int
    token: str = field(repr=False)

    async def submit(self, client: httpx.AsyncClient) -> str:
        """Check the HTTP and domain results before counting a response."""
        response = await client.post(
            "/v1/envelopes", json=self.body, headers={"Authorization": f"Bearer {self.token}"}
        )
        response.raise_for_status()
        data = response.json()
        _check(data.get("mandate_id") == self.mandate_id, "Unexpected Mandate ID")
        if data["allowed"] is True:
            payment = data["payment"]
            _check(
                payment["id"] == f"order_{self.mandate_id}"
                and payment["amount"] == self.amount_paise
                and payment["currency"] == "INR"
                and data["reason_code"] is None,
                "Unexpected order",
            )
            return "allowed"
        _check(data["allowed"] is False and data["payment"] is None, "Malformed Refusal")
        return str(data["reason_code"])


async def _prepare(
    client: httpx.AsyncClient, mid: str, key: str, offer: CatalogItem
) -> tuple[SignedRequest, SignedRequest]:
    price = offer.unit_amount_paise
    mandate = Mandate(
        mandate_id=mid,
        agent_id=_AGENT,
        protocol=Protocol.AP2,
        max_amount_paise=price,
        sku_allowlist=[offer.sku],
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    (await client.post("/v1/mandates/store", json=mandate.authority())).raise_for_status()

    def signed(quantity: int) -> SignedRequest:
        proposal = Proposal(
            mandate_id=mid,
            merchant_id="m_test",
            quoted_total_paise=quantity * price,
            items=[OrderItem(sku=offer.sku, quantity=quantity, unit_amount_paise=price)],
        )
        body = {
            "protocol": "ap2",
            "envelope": mandate.authority(),
            "proposal": proposal.model_dump(mode="json", by_alias=True),
        }
        return SignedRequest(mid, body, quantity * price, sign_checkout(mandate, proposal, key))

    return signed(2), signed(1)


async def _setup(client: httpx.AsyncClient) -> tuple[str, CatalogItem]:
    private, public = generate_es256_keypair()
    response = await client.post("/v1/agents", json={"agent_id": _AGENT, "public_key_pem": public})
    response.raise_for_status()
    catalog = await client.get("/v1/catalog", params={"merchant_id": "m_test"})
    catalog.raise_for_status()
    return private, CatalogItem.model_validate(catalog.json()["items"][0])


async def _measure(
    count: int, concurrency: int, operation: Callable[[int], Awaitable[None]]
) -> dict[str, Any]:
    # Workers take the next item only when their previous response is checked.
    # No unbounded queue of tasks and no client-side queue time in the percentiles.
    jobs = iter(range(1, count + 1))
    samples: list[int] = []
    active = peak = 0

    async def worker() -> None:
        nonlocal active, peak
        for index in jobs:
            active += 1
            peak = max(active, peak)
            start = perf_counter_ns()
            await operation(index)
            samples.append(perf_counter_ns() - start)
            active -= 1

    start = perf_counter_ns()
    async with asyncio.TaskGroup() as group:
        for _ in range(concurrency):
            group.create_task(worker())
    elapsed = perf_counter_ns() - start
    _check(
        len(samples) == count and peak == concurrency, "Load did not reach configured concurrency"
    )
    ordered = sorted(samples)
    return {
        "samples_ns": samples,
        "elapsed_ns": elapsed,
        "peak_in_flight": peak,
        "rps": round(count * 1e9 / elapsed, 3),
        **{
            f"p{p}_ms": round(ordered[math.ceil(count * p / 100) - 1] / 1e6, 3)
            for p in (50, 95, 99)
        },
    }


async def _audit(client: httpx.AsyncClient, expected: dict[str, Counter[str]], price: int) -> int:
    """Verify the whole chain and the exact decision multiset for each Mandate."""
    from src.config import settings

    response = await client.get(
        "/v1/audit/export", headers={"X-API-Key": settings.AUDIT_ADMIN_API_KEY}
    )
    response.raise_for_status()
    export = response.json()
    _check(export["chain_ok"] is True, "Audit verification failed")
    actual: dict[str, Counter[str]] = defaultdict(Counter)
    for row in export["entries"]:
        mid = row["mandate_id"]
        meta = json.loads(row["metadata_json"])
        outcome = row["outcome"]
        if outcome == "refusal":
            outcome = meta["reason_code"]
        else:
            _check(meta["order_id"] == f"order_{mid}", "Misattributed Audit event")
            if outcome == "captured":
                _check(meta["payment_id"] == f"pay_order_{mid}_captured", "Misattributed capture")
            else:
                _check(meta["amount_paise"] == price and meta["currency"] == "INR", "Wrong amount")
        actual[mid][f"{row['action']}/{outcome}"] += 1
    _check(actual == expected, "Unexpected or missing Audit events")
    return len(export["entries"])


async def _verify_payment(client: httpx.AsyncClient, mid: str, *, captured: bool) -> None:
    response = await client.get(f"/v1/mandates/{mid}")
    response.raise_for_status()
    data = response.json()
    _check(
        data["mandate_id"] == mid
        and data["payment_status"] == ("captured" if captured else None)
        and data["last_payment_id"] == (f"pay_order_{mid}_captured" if captured else None),
        "Payment missing, premature or misattributed",
    )


async def _profile(directory: Path, count: int, concurrency: int) -> dict[str, Any]:
    provider = OfflineOrders()
    async with offline_client(directory / f"workers-{concurrency}.db", provider) as client:
        key, offer = await _setup(client)
        cases = [await _prepare(client, f"bench-{i}", key, offer) for i in range(count + 1)]

        async def refuse(index: int) -> None:
            result = await cases[index][0].submit(client)
            _check(result == "over_limit", "Expected over_limit Refusal")

        async def accept(index: int) -> None:
            result = await cases[index][1].submit(client)
            _check(result == "allowed", "Valid request refused")

        async def capture(index: int) -> None:
            result = await simulate_payment(
                client, f"order_bench-{index}", offer.unit_amount_paise, "captured"
            )
            _check(result == "applied", "Missing payment update")

        metrics = {}
        for name, operation in (("over_limit", refuse), ("checkout", accept), ("capture", capture)):
            await operation(0)  # One untimed warm-up for this path.
            metrics[name] = await _measure(count, concurrency, operation)
            if name == "over_limit":
                _check(not provider.calls, "Refusal reached provider")
            if name == "checkout":
                _check(
                    set(provider.orders) == {case.mandate_id for _, case in cases}, "Wrong receipts"
                )
        _check(provider.calls == ["POST"] * (count + 1), "Unexpected provider traffic")
        for _, case in cases:
            await _verify_payment(client, case.mandate_id, captured=True)
        expected = Counter(
            ["checkout.execute/over_limit", "checkout.execute/ok", "webhook.apply/captured"]
        )
        events = await _audit(
            client, {case.mandate_id: expected for _, case in cases}, offer.unit_amount_paise
        )
        return {
            "concurrency": concurrency,
            "metrics": metrics,
            "provider_posts": len(provider.calls),
            "chain_ok": True,
            "audit_events": events,
        }


async def _burst(
    size: int, operation: Callable[[], Awaitable[str]], winner: str, duplicate: str
) -> tuple[Counter[str], int]:
    gate = asyncio.Barrier(size)
    active = peak = 0

    async def attempt() -> str:
        nonlocal active, peak
        await gate.wait()
        active += 1
        peak = max(peak, active)
        try:
            return await operation()
        finally:
            active -= 1

    async with asyncio.TaskGroup() as group:
        jobs = [group.create_task(attempt()) for _ in range(size)]
    outcomes = Counter(job.result() for job in jobs)
    _check(peak == size, "Stress burst did not overlap")
    _check(
        outcomes == {winner: 1, duplicate: size - 1},
        f"Expected one {winner} and {size - 1} {duplicate}",
    )
    return outcomes, peak


async def _stress(directory: Path, size: int) -> dict[str, Any]:
    provider = OfflineOrders(lost_receipt="lost_reply")
    report: dict[str, Any] = {"burst_size": size}
    expected = {}
    async with offline_client(directory / "stress.db", provider) as client:
        key, offer = await _setup(client)
        for mid in ("normal", "lost_reply"):
            _, case = await _prepare(client, mid, key, offer)
            order_id = f"order_{mid}"
            lost = mid == "lost_reply"
            before = len(provider.calls)
            winner = "executor_failure" if lost else "allowed"
            peaks: dict[str, int] = {}
            outcomes, peaks["checkout"] = await _burst(
                size, lambda: case.submit(client), winner, "order_already_requested"
            )
            details: dict[str, Any] = {"checkout": outcomes}
            actions = Counter(
                {"checkout.execute/order_already_requested": size - 1, "webhook.apply/captured": 1}
            )
            actions["checkout.execute/executor_failure" if lost else "checkout.execute/ok"] += 1

            async def capture() -> str:
                return await simulate_payment(client, order_id, offer.unit_amount_paise, "captured")

            async def recover() -> str:
                response = await client.post(f"/v1/mandates/{mid}/reconcile")
                response.raise_for_status()
                body = response.json()
                _check(body["order_id"] == order_id and body["mandate_id"] == mid, "Wrong recovery")
                return str(body["status"])

            if lost:
                details["early_event"] = await capture()
                _check(details["early_event"] == "order_pending", "Early payment must wait")
                details["recovery"], peaks["recovery"] = await _burst(
                    size, recover, "reconciled", "already_recorded"
                )
                actions["checkout.reconcile/ok"] += 1
            await _verify_payment(client, mid, captured=False)
            details["capture"], peaks["capture"] = await _burst(
                size, capture, "applied", "already_processed"
            )
            await _verify_payment(client, mid, captured=True)
            calls = provider.calls[before:]
            reads = calls.count("GET")
            _check(
                calls == ["POST"] + ["GET"] * reads and mid in provider.orders,
                "Expected one provider POST per Mandate",
            )
            # A concurrent reader may see the completed binding and need no lookup.
            if lost:
                _check(2 <= reads <= 2 * size and reads % 2 == 0, "Incomplete recovery lookup")
            else:
                _check(reads == 0, "Unexpected provider lookup")
            report[mid] = {
                **details,
                "peak_in_flight": peaks,
                "provider_posts": calls.count("POST"),
                "provider_gets": reads,
                "payment_status": "captured",
            }
            expected[mid] = actions
        events = await _audit(client, expected, offer.unit_amount_paise)
    return {**report, "chain_ok": True, "audit_events": events}


async def _run(directory: Path, args: argparse.Namespace) -> dict[str, Any]:
    profiles = [await _profile(directory, args.requests, workers) for workers in args.concurrency]
    return {
        "schema_version": 1,
        "environment": {
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "os": platform.system(),
            "machine": platform.machine(),
            "transport": "in-process ASGI",
            "provider": "simulated",
        },
        "requests_per_workload": args.requests,
        "warmup_per_workload": 1,
        "profiles": profiles,
        "stress": await _stress(directory, args.burst),
    }


def main() -> None:
    """Run a bounded local benchmark and emit results only after all checks pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--requests", type=int, default=100, help="Samples per path and level (1–1000)"
    )
    parser.add_argument(
        "--concurrency", type=int, nargs="+", default=[1, 8, 32], help="Worker counts (1–64)"
    )
    parser.add_argument("--burst", type=int, default=32, help="Simultaneous copies per race (2–64)")
    parser.add_argument(
        "--json", action="store_true", help="Include machine-readable raw timing samples"
    )
    args = parser.parse_args()
    if not 1 <= args.requests <= 1000 or not 2 <= args.burst <= 64:
        parser.error("Use 1–1000 requests and a burst of 2–64.")
    if (
        len(set(args.concurrency)) != len(args.concurrency)
        or len(args.concurrency) > 8
        or not all(1 <= n <= min(args.requests, 64) for n in args.concurrency)
    ):
        parser.error("Use up to eight distinct worker counts, each 1–64 and at most --requests.")
    with TemporaryDirectory() as directory:
        configure_offline(directory)
        report = asyncio.run(_run(Path(directory), args))
    if args.json:
        print(json.dumps(report, separators=(",", ":")))
        return
    print(f"Offline ASGI · simulated provider · {args.requests} measured requests per row")
    print("Workers  Workload       Req/s    p50 ms    p95 ms    p99 ms")
    for profile in report["profiles"]:
        for name, timing in profile["metrics"].items():
            print(
                f"{profile['concurrency']:>7}  {name:<12}{timing['rps']:>8.2f}"
                f"{timing['p50_ms']:>10.2f}{timing['p95_ms']:>10.2f}{timing['p99_ms']:>10.2f}"
            )
    print(f"Stress passed · {args.burst} concurrent copies · one order and one capture per Mandate")
    print(f"Lost reply recovered once · {report['stress']['audit_events']} stress events verified")


if __name__ == "__main__":
    main()
