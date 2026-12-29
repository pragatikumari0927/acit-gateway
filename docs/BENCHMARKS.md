# Checkout performance and duplicate handling

How much work does a signed checkout take, and what survives a burst of retries? Measure those questions separately. The [benchmark](../src/benchmark.py) times distinct Mandates first, then races copies of a single request in a fresh database.

```sh
uv run --locked python -m src.benchmark --requests 100 --concurrency 1 8 32 --burst 64
```

Run from the repository root with Python 3.11–3.13. After installing dependencies, the command works offline. It generates temporary keys, uses the installed Razorpay SDK with a [simulated HTTP transport](../src/offline.py) and removes the databases on exit. This default mode needs no database URL or credentials. Add `--json > benchmark.json` for raw samples and outcome counts.

## SQLite versus PostgreSQL

[Start a disposable server](DATABASES.md#compare-both-engines-without-provider-keys) and add `--compare-postgres` to repeat each profile on PostgreSQL. The runs alternate which backend goes first. Setup, migrations, signature generation and one warm-up request per workload are outside the timed interval. Each engine gets a five-connection budget. SQLite reserves one connection for the writer. PostgreSQL uses asyncpg over TCP with an independent lock for each payment row and a shared Audit tail.

[CI](../.github/workflows/postgres.yml) uses the same Gateway image and runner for both engines, with data on tmpfs. The `database-comparison` artifact contains `databases.json` with one complete report per backend. Each includes three workloads × four worker counts × 100 raw samples, actual peak concurrency, elapsed time, percentiles and rates. A separate 64-copy burst checks both normal and lost replies. CI fails on an incorrect result or differing race outcomes. Cross-engine speed differences are descriptive. The [paired SQLite regression check](#automated-regression-detection) still compares revisions independently.

These are closed-loop, single-process measurements. PostgreSQL includes the local server round trip. Neither engine incurs provider latency. Hardware, filesystem durability, deployment distance and competing workers can change the ranking.

## Multi-instance concurrency

Can two Gateway processes create orders for the same Mandate? Run the following command inside the [disposable PostgreSQL example](DATABASES.md#compare-both-engines-without-provider-keys), after setting `ACIT_TEST_POSTGRES_URL`. The test creates and drops its own database. It ignores the operator's `DATABASE_URL` and uses generated keys and one shared order simulator.

```sh
uv run --locked python -m src.instances --instances 4 --copies 16
```

Each of the four Python processes starts its own FastAPI application and PostgreSQL connection pool. Each submits 16 copies of the same request per round. The coordinator holds a table lock until PostgreSQL reports a blocked writer from **every** pool. Five rounds must overlap this way. If a process never reaches the lock, the run fails.

| Scenario | Competing requests | Required result |
| --- | --- | --- |
| Normal checkout | 64 checkouts, then 64 captures | One order POST, one allowed checkout, one applied capture |
| Reply lost after order creation | 64 checkouts, 64 reconciliations, then 64 captures | One order POST, one lost reply, one order binding, one applied capture |

In the second case an early payment notification must remain retryable until the order is bound. Concurrent recovery shares reads within each process. Four processes make eight simulated GETs in total, one receipt search and one lookup by ID per process. No retry creates another order.

After all workers exit, a fresh application resubmits both signed events. Both must return `already_processed`. The test checks both stored payment IDs and the entire Audit chain of 131 events (128 checkout decisions, one reconciliation and two captures).

[CI](../.github/workflows/postgres.yml) saves `instances.json` in the `database-comparison` artifact. For a smaller run, choose 2–4 processes and 1–16 copies per process. The harness forces contention on a single host with in-process HTTP requests. Use it to check correctness across processes. Throughput scaling, network partitions and real provider latency remain unmeasured.

## What the numbers mean

Every worker count starts a new FastAPI lifespan with a fresh SQLite WAL file or PostgreSQL database. A worker submits the next request when the previous response has been checked. Workloads run in this order against the same set of Mandates.

| Workload | Request | Required outcome |
| --- | --- | --- |
| `over_limit` | Signed cart for two ₹199 items against a ₹199 limit | Refusal with no provider call |
| `checkout` | Signed cart for one item within the same limit | One new order per Mandate for 19,900 paise |
| `capture` | Signed payment notification for each order | One applied update with the correct payment ID |

The timer includes HTTPX, in-process ASGI routing, signature verification, database work, response validation and any simulated SDK call. Capture includes generating the notification signature. App startup, Agent enrollment, Catalog lookup, cart signing, one warm-up per workload and final state and Audit reads are outside the timer. With 100 samples per row, each database must contain 101 orders and 303 verified Audit entries, including warm-ups.

- **Requests/s** divides the completed sample count by wall time for the whole workload. Overlapping request times do not add up to wall time.
- **p50, p95 and p99** use the nearest rank of individual durations. For 100 requests, p95 is the 95th shortest duration. The JSON includes nanosecond samples, elapsed time and peak requests in flight.
- **Workers** are concurrent tasks in a single process. This closed-loop test excludes network, TLS, external provider delays and waiting in a load generator queue. It cannot establish production capacity or a service-level objective.

## Checkout tail latency

A successful warm checkout now borrows a connection four times and issues eight SQL statements. The [request tests](../tests/integration/test_reconciliation.py) previously counted six borrows and 14 statements. Related reads share a query, the reservation still checks current spending authority after acquiring the writer lock, and one conditional update binds the order. A capture reads the order and Mandate together, bringing its statement count from six to five. File-backed SQLite reuses up to five connections per engine.

This table compares [the baseline](https://github.com/pragatikumari0927/acit-gateway/commit/2c243dedb62fc077c6ccc210a202d8be00695956) with those changes. Each cell shows **before → after**, using the median of three runs per revision. Each revision ran alone on the same Linux x86-64 host with Python 3.12.16, SQLite 3.55.0 and tmpfs. Pairs one and three ran the baseline first. Pair two reversed the order.

```sh
TMPDIR=/dev/shm uv run --locked python -m src.benchmark --requests 100 --concurrency 1 8 32 64 --burst 64 --json
```

| Workers | Workload | Requests/s | p50 ms | p95 ms | p99 ms |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | checkout | 52.19 → 61.47 | 17.46 → 14.11 | 24.63 → 24.88 | 32.79 → 63.57 |
| 1 | over_limit | 90.56 → 110.83 | 9.36 → 7.61 | 15.37 → 12.68 | 26.41 → 17.14 |
| 1 | capture | 148.89 → 148.72 | 6.24 → 6.30 | 10.03 → 9.19 | 10.73 → 14.55 |
| 8 | checkout | 45.15 → 53.04 | 163.01 → 140.02 | 284.32 → 196.48 | 311.18 → 201.66 |
| 8 | over_limit | 74.00 → 99.51 | 98.91 → 78.48 | 162.65 → 135.88 | 213.81 → 140.76 |
| 8 | capture | 163.57 → 147.25 | 48.93 → 48.16 | 58.12 → 119.06 | 60.45 → 122.15 |
| 32 | checkout | 43.88 → 63.70 | 686.86 → 508.44 | 926.48 → 608.04 | 978.82 → 651.68 |
| 32 | over_limit | 73.20 → 103.47 | 415.55 → 311.34 | 691.08 → 440.18 | 737.37 → 471.28 |
| 32 | capture | 146.91 → 142.61 | 206.71 → 215.62 | 235.85 → 262.14 | 238.44 → 276.83 |
| 64 | checkout | 40.14 → 70.88 | 1422.00 → 736.74 | 2043.22 → 1063.89 | 2056.32 → 1087.47 |
| 64 | over_limit | 73.90 → 97.45 | 878.59 → 642.18 | 1215.59 → 904.36 | 1221.04 → 916.40 |
| 64 | capture | 103.84 → 191.83 | 498.53 → 269.86 | 609.11 → 341.59 | 633.20 → 355.36 |

Checkout p95 fell in all three pairs at 32 and 64 workers. At 64 workers the median fell by 48%. Results varied at lower concurrency. In this table, single-worker checkout p99 rose from 32.79 to 63.57 ms and eight-worker capture p95 rose from 58.12 to 119.06 ms. Capture p95 also rose by 11% at 32 workers.

A separate five-pair check used the same command with `--concurrency 1 8`, alternating which revision ran first. The two low-concurrency increases did not repeat in the medians. Single-worker checkout p99 went from 36.69 to 24.19 ms, and eight-worker capture p95 went from 91.67 to 68.58 ms. Each run has just 100 samples per row. Use repeated comparisons before drawing conclusions from individual tail measurements.

## SQLite transaction stalls

A request may wait in the application queue, then hold the writer slot while SQLite works or Python waits to resume. To distinguish these intervals, a local probe on [the previous revision](https://github.com/pragatikumari0927/acit-gateway/commit/4460c66748d54852ccc0520240246a176327b519) timed queue admission and release, driver calls, transaction state and event-loop resumption. At 32 workers a checkout refusal held the slot for 465 ms, with a transaction open for 444 ms. Driver calls took 22 ms in total. The loop took 269 ms to resume after just the Audit tail query. This happened without an injected delay. The longest pauses varied with host load and the probe itself adds overhead.

The [storage tests](../tests/integration/test_sqlite_writers.py) reproduce the dependency without a latency threshold. Once a standalone append acquires the SQLite writer, the request loop waits on a second connection trying to write. That second connection can acquire the lock and see the committed entry only if the original transaction can finish independently. Another test occupies the default executor used for provider calls while a write completes.

The [file-backed writer](ARCHITECTURE.md#audit-and-storage) removes the handoffs between database statements. The request can still wait for admission, for the loop to deliver the result, for another process holding SQLite or for storage. An in-memory database keeps its one shared connection.

Five fresh pairs alternated which revision ran first, starting with the baseline. Each used `--requests 320 --concurrency 32 --burst 64` on Linux x86-64 with Python 3.12.16, SQLite 3.55.0, tmpfs and simulated provider HTTP. A lighter probe timed the writer slot from admission to release and the write interval from the start of the first INSERT, UPDATE or BEGIN IMMEDIATE through SQLAlchemy's `after_commit`. The latter includes lock acquisition and Python work. Neither interval includes waiting in the application queue.

| Operation | Write interval p95, ms | Pairs with lower write p95 | Writer slot p95, ms |
| --- | ---: | ---: | ---: |
| Refusal Audit | 14.50 → 10.18 | 4/5 | 16.23 → 13.02 |
| Reserve order | 8.70 → 8.37 | 2/5 | 10.54 → 10.95 |
| Bind order and append Audit | 13.72 → 9.16 | 5/5 | 16.50 → 11.46 |
| Apply capture | 6.27 → 3.93 | 5/5 | 7.27 → 5.03 |

Each cell compares medians of five run-level p95 values. End-to-end capture p95 went from 239.49 to 170.33 ms and checkout from 724.06 to 619.98 ms. Both improved in three of five pairs. The reservation slot took slightly longer in four pairs. The 465 ms outlier did not recur on either revision in these lighter runs. Use the blocked-loop test to check the underlying behavior and the [performance workflow](#automated-regression-detection) to check request timings without probes.

## SQLite write contention

The [writer queue](ARCHITECTURE.md#audit-and-storage) lets a task wait for its turn before borrowing a SQLite connection. Readers can keep using other connections in the pool. A single shared connection for all traffic would also serialize reads.

The table compares [the previous revision](https://github.com/pragatikumari0927/acit-gateway/commit/51d0411ce5d9668863e8f83bec7152679e258f37) with the [writer queue in PR #40](https://github.com/pragatikumari0927/acit-gateway/pull/40). Each cell shows **before → after**. Values are medians of three runs per revision on the same Linux x86-64 host with Python 3.12.16, SQLite 3.55.0 and a temporary database on tmpfs. The opening command ran with `--json`, one process at a time. The first and third pairs ran the previous revision first. The second pair reversed that order.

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

## Automated regression detection

The [performance workflow](../.github/workflows/performance.yml) compares the checked-out commit to its first parent on the same runner. For a pull request this compares GitHub’s proposed merge to the exact base commit. For a merge on `main` it compares the result with the previous tip. The job records both commit IDs and uses the candidate’s locked Python environment for both trees. It measures source changes under those dependencies. It cannot isolate the impact of a dependency upgrade.

Each of five pairs runs both revisions serially in fresh interpreters. Odd pairs start with the base and even pairs start with the candidate. Each revision runs 100 requests per workload with 32 and 64 workers, then both 64-copy races. The [comparison script](../scripts/check_performance.py) blocks network connections in the benchmark processes, discards inherited credentials and checks the reported rates and percentiles against the samples.

For each workload and worker count, either of these outcomes fails the check.

- In at least four of five pairs, p95 rises by **at least 30% and at least 50 ms**.
- In at least four of five pairs, throughput falls by **at least 20%**.

The two counts are independent. One noisy pair cannot fail the check by itself. The absolute latency floor limits sensitivity to small delays and the repeated-pair rule limits sensitivity to runner load. These thresholds target substantial changes under contention. Small cumulative changes or delays at other worker counts can pass. Inspect the medians and both counts in the job summary. The `performance-comparison` artifact retains the ten JSON reports for 14 days.

To repeat a comparison on Linux, run from the candidate root with a clean checkout. Replace `HEAD^1` with another baseline commit when needed.

```bash
set -eo pipefail
work=$(mktemp -d)
mkdir "$work/base"
git archive HEAD^1 | tar -xf - -C "$work/base"
TMPDIR=/dev/shm uv run --locked python scripts/check_performance.py \
  --base "$work/base" --output "$work/results"
```

Exit code 0 means the comparison passed. Code 1 identifies a repeated regression. Code 2 means the comparison could not complete, for example because a benchmark failed, the report was inconsistent or the output directory already existed.
