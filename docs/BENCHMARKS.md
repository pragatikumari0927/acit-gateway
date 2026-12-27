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

## A local baseline

Each cell is the median of that metric from three consecutive runs of the command above with JSON output on Linux x86-64, Python 3.12.16, SQLite 3.55.0 and temporary storage on tmpfs. These are independent runs with 100 samples per row per run. For comparisons, keep the host, storage, versions, workload sizes and background load consistent.

| Workers | Workload | Requests/s | p50 ms | p95 ms | p99 ms |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | over_limit | 135.17 | 7.24 | 9.03 | 11.44 |
| 1 | checkout | 67.41 | 13.00 | 19.46 | 28.75 |
| 1 | capture | 195.93 | 4.64 | 5.79 | 6.16 |
| 8 | over_limit | 97.22 | 42.08 | 228.40 | 707.63 |
| 8 | checkout | 61.29 | 50.84 | 551.92 | 990.74 |
| 8 | capture | 146.86 | 9.91 | 147.11 | 551.92 |
| 32 | over_limit | 92.17 | 235.60 | 720.31 | 962.96 |
| 32 | checkout | 52.55 | 391.75 | 1310.18 | 1705.02 |
| 32 | capture | 112.00 | 106.98 | 593.37 | 788.65 |

On this host, moving from one to 32 workers lowered checkout throughput and raised p95 from 19 ms to 1.31 s. The measurements include time waiting for other work. Profiling database lock waits and connection checkout time separately would help locate the bottleneck.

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
