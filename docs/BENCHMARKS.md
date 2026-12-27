# Checkout performance and duplicate handling

How much work does a signed checkout take, and what survives a burst of retries? Measure those questions separately. The [benchmark](../src/benchmark.py) times distinct Mandates first, then races copies of a single request in a fresh database.

```sh
uv run --locked python -m src.benchmark --requests 100 --concurrency 1 8 32 --burst 64
```

Run from the repository root with Python 3.11–3.13. After installing dependencies, the command works offline. It generates temporary keys, uses the installed Razorpay SDK with a [simulated HTTP transport](../src/offline.py) and removes the databases on exit. It accepts no URL or credentials. Add `--json > benchmark.json` for raw samples and outcome counts.

## What the numbers mean

Every worker count starts a new FastAPI lifespan with a fresh SQLite file in WAL mode. A worker submits the next request when the previous response has been checked. Workloads run in this order against the same set of Mandates.

| Workload | Request | Required outcome |
| --- | --- | --- |
| `over_limit` | Signed cart for two ₹199 items against a ₹199 limit | Refusal with no provider call |
| `checkout` | Signed cart for one item within the same limit | One new order per Mandate for 19,900 paise |
| `capture` | Signed payment notification for each order | One applied update with the correct payment ID |

The timer includes HTTPX, in-process ASGI routing, signature verification, database work, response validation and any simulated SDK call. Capture includes generating the notification signature. App startup, Agent enrollment, Catalog lookup, cart signing, one warm-up per workload and final state and Audit reads are outside the timer. With 100 samples per row, each database must contain 101 orders and 303 verified Audit entries, including warm-ups.

- **Requests/s** divides the completed sample count by wall time for the whole workload. Overlapping request times do not add up to wall time.
- **p50, p95 and p99** use the nearest rank of individual durations. For 100 requests, p95 is the 95th shortest duration. The JSON includes nanosecond samples, elapsed time and peak requests in flight.
- **Workers** are concurrent tasks in a single process. This closed-loop test excludes network, TLS, external provider delays and waiting in a load generator queue. It cannot establish production capacity or a service-level objective.

## SQLite write contention

The [writer queue](ARCHITECTURE.md#audit-and-storage) lets a task wait for its turn before borrowing a SQLite connection. Readers can keep using other connections in the pool. A single shared connection for all traffic would also serialize reads.

The table compares [the previous revision](https://github.com/pragatikumari0927/acit-gateway/commit/51d0411ce5d9668863e8f83bec7152679e258f37) with this change. Each cell shows **before → after**. Values are medians of three runs per revision on the same Linux x86-64 host with Python 3.12.16, SQLite 3.55.0 and a temporary database on tmpfs. The command above ran with `--json`, one process at a time. The first and third pairs ran the previous revision first. The second pair reversed that order.

| Workers | Workload | Requests/s | p50 ms | p95 ms | p99 ms |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | over_limit | 132.06 → 120.86 | 7.07 → 7.57 | 10.09 → 10.57 | 12.85 → 13.30 |
| 1 | checkout | 73.76 → 70.50 | 13.02 → 13.00 | 18.10 → 15.96 | 20.06 → 20.18 |
| 1 | capture | 206.66 → 196.68 | 4.90 → 4.98 | 6.09 → 6.28 | 7.69 → 6.76 |
| 8 | over_limit | 83.83 → 101.11 | 49.36 → 76.57 | 222.96 → 111.34 | 563.47 → 133.60 |
| 8 | checkout | 54.13 → 61.11 | 53.96 → 124.04 | 560.13 → 218.88 | 1156.90 → 222.71 |
| 8 | capture | 154.92 → 188.65 | 10.09 → 41.33 | 235.53 → 51.85 | 543.49 → 58.61 |
| 32 | over_limit | 88.08 → 93.79 | 247.91 → 340.01 | 769.78 → 530.66 | 1067.31 → 567.18 |
| 32 | checkout | 56.64 → 63.57 | 395.79 → 470.86 | 1261.47 → 689.68 | 1616.66 → 730.08 |
| 32 | capture | 111.84 → 197.36 | 109.35 → 160.63 | 568.05 → 171.90 | 791.37 → 180.46 |

**The slowest checkouts improved, with a cost at the median.** At 32 workers, checkout throughput rose 12.2% and p95 fell 45.3%. Checkout p95 ranged from 1,049 to 1,361 ms before and 625 to 743 ms after. The queue spreads the wait across more requests. At eight workers, median checkout latency rose from 54 to 124 ms. At one worker, throughput fell 4.4%. These local runs describe the tradeoff for this workload.

In a separate diagnostic run, SQLAlchemy cursor timings at 32 workers put p95 for the reservation insert at 435 ms before queuing and 2.45 ms after. The `BEGIN IMMEDIATE` used to record the order moved from 332 ms to 2.84 ms. These statement timings exclude time in the application queue. The table above includes that time. Use the end-to-end numbers when comparing checkout behavior.

The [storage tests](../tests/integration/test_sqlite_writers.py) keep an open write transaction while checking that queued writers borrow no connections, reads see committed state and another database can write. They also exercise rollback, cancellation and concurrent first reads. CI checks these behaviors on every change. Repeat timing comparisons on the same host and storage, since runner load can change the results.

## What the stress test proves

A barrier releases 64 tasks together for each burst. All 64 requests must overlap in flight. The test checks domain results even when the HTTP status is 200.

1. **Normal response.** One checkout succeeds. The other 63 return `order_already_requested`.
2. **Lost response.** For a second Mandate, the provider accepts the order and loses the reply. One checkout returns `executor_failure` and 63 return `order_already_requested`. An early payment event receives HTTP 503 with `order_pending`. Of 64 recovery requests, one records the existing order and 63 see `already_recorded`.
3. **Redelivery.** For each Mandate, 64 copies of the same signed payment event yield one `applied` and 63 `already_processed`. The initial payment state must be empty and the final payment ID must match its order.

Each scenario permits exactly one Orders POST. The two Mandates together produce 128 checkout decisions, one recovery and two payment updates. The test verifies the Audit chain and matches all 131 events to the expected Mandates and outcomes.

**Provider reads per recovery burst.** The [original Docker run](https://github.com/pragatikumari0927/acit-gateway/actions/runs/52121619425) made 120 simulated GETs. Replaying the same 64-way race locally reproduced 120 reads. After [sharing overlapping recoveries](ARCHITECTURE.md#order-recovery), the same local test made **two** reads, a receipt search and a fetch by ID. CI requires exactly two reads across the entire successful recovery burst. The normal checkout requires zero. See `stress.lost_reply.provider_gets` in the JSON report.

## What CI enforces

The [test workflow](../.github/workflows/test.yml) runs the same workload in the application image with networking disabled, a read-only root and temporary storage on tmpfs. An unexpected result, missing sample, insufficient overlap, invalid payment state or incorrect Audit history fails the run. Shared runner speeds vary, so there is no fixed latency target.

Open a [test run on main](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml?query=branch%3Amain) for the summary table. The `offline-benchmark` artifact contains `benchmark.json` for 14 days. The [CLI tests](../tests/integration/test_benchmark.py) recompute timings from raw samples, block network access and inject incorrect responses to check failure handling.
