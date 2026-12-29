# ACIT Gateway

[![Tests and Docker](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml)

**A checkout gateway for software agents, built with FastAPI, SQLite or PostgreSQL, and Razorpay test mode.** A User approves ₹199 for one item. What happens if an Agent changes the price, submits twice, or loses the order response?

ACIT checks the signed cart against the Merchant’s Catalog and the User’s spending limit. It reserves one order per Mandate before contacting Razorpay. A signed webhook confirms payment separately.

The Agent runs outside the gateway and keeps its private signing key. Deterministic Python checks the request. The gateway handles no card details or live funds.

[Transaction explorer](#explore-the-audit-trail) · [Benchmarks](#benchmark-checkout) · [Databases](docs/DATABASES.md) · [Grafana](#watch-a-recovery-in-grafana) · [Architecture](docs/ARCHITECTURE.md) · [HTTP contract](docs/SPEC.md) · [Failure scenarios](#failure-scenarios)

## Explore the audit trail

A network timeout leaves the Merchant with a question. Did the provider receive the order? Follow **Order recovery** through the lost reply, the receipt lookup and the signed payment event.

```sh
uv run --locked python -m src.dashboard
```

Open `build/acit-dashboard.html` in a browser. The file works offline. No API keys, server or frontend build are required. To run it again, choose a new filename with `--output build/second.html`.

[![ACIT explorer with six Mandates. The selected ₹199 order shows an uncertain response, a verified recovery and one simulated capture.](docs/images/transaction-explorer.png)](docs/images/transaction-explorer.png)

- Search for `over_limit` or `order_already_requested`, then expand any event to see the evidence. **Refusal events** includes unsuccessful attempts on orders that later succeeded.
- Select **Chain verified → Test a change** to alter a temporary copy and see the first failed check. The original stays intact.
- **Save JSON** exports all events. **Open export** verifies a full `GET /v1/audit/export` response on this device. Keep real test exports private. The viewer accepts up to 5 MiB and 5,000 events.

The [generator](src/dashboard.py) runs six signed scenarios through FastAPI and temporary SQLite. It simulates provider HTTP and payment events. Four orders produce two captures totalling ₹597, one failed payment and one pending payment. One early event waits for reconciliation. Duplicate deliveries add no Audit entries. See [how the viewer verifies data](docs/ARCHITECTURE.md#offline-transaction-explorer).

## Run the demo

From the repository root, use Python 3.11–3.13 and [uv](https://docs.astral.sh/uv/).

```sh
uv run --locked python -m src.demo
```

The first run downloads dependencies. The demo needs no Razorpay credentials or running server. It uses FastAPI, temporary SQLite, fresh ES256 keys and the installed Razorpay SDK. The SDK's HTTP response and the signed payment notification are simulated. The database is removed on exit.

| What the demo sends | Expected result |
| --- | --- |
| Hidden instructions in a Protocol envelope | `idpi_detected` |
| Two ₹199 widgets against a ₹199 Mandate | `over_limit` |
| One widget, signed by the registered Agent | One simulated order for 19,900 paise |
| A second request with the same Mandate | `order_already_requested` |
| A signed capture notification, delivered twice | `applied`, then `already_processed` |

The final line should read **Audit chain verified  5 events for this Mandate**. The duplicate notification adds no event.

## Benchmark checkout

What happens when 64 copies of the same signed cart arrive together? Run the network-free test with temporary keys and SQLite.

```sh
uv run --locked python -m src.benchmark --requests 100 --concurrency 1 8 32 --burst 64
```

The benchmark measures throughput and p50, p95 and p99 latency for refusals, successful checkouts and signed payment notifications. It also races duplicate requests, drops an order response after simulated acceptance and checks that recovery records the order once. Each scenario must produce one provider order, one payment update and a valid Audit chain.

The Docker test requires exactly **two provider reads for 64 simultaneous recovery requests** in one process. A receipt search finds the candidate and a fetch by order ID verifies it. SQLite writers queue before borrowing a connection. See the [checkout measurements](docs/BENCHMARKS.md#checkout-tail-latency) for latency with up to 64 workers and the tests that limit database work per request.

[Performance CI](docs/BENCHMARKS.md#automated-regression-detection) compares each proposed merge with its base on the same runner. It flags repeated increases in p95 latency or drops in throughput across five paired runs. The job summary shows which workload slowed down, and the artifact includes raw timings for both revisions.

See the [before-and-after measurements](docs/BENCHMARKS.md#sqlite-write-contention) or the [latest Docker runs](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml?query=branch%3Amain). Add `--json` for raw samples. The provider runs in memory, so these measurements exclude network and Razorpay latency.

## Compare SQLite and PostgreSQL

SQLite remains the default. The [PostgreSQL workflow](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/postgres.yml) runs both engines in Docker at 1, 8, 32 and 64 workers. It records 2,400 request timings and checks that 64 concurrent copies produce the same payment and recovery outcomes on both engines.

The [multi-instance test](docs/BENCHMARKS.md#multi-instance-concurrency) forces four independent Gateway processes to compete for the same orders. It checks that only one order is created per Mandate, then restarts the Gateway and replays both payments to verify duplicate protection.

[Run the comparison locally](docs/DATABASES.md#compare-both-engines-without-provider-keys) with a disposable server and simulated payments. The [migration guide](docs/DATABASES.md#move-an-existing-sqlite-installation) covers moving a verified SQLite backup to an empty PostgreSQL database.

## Rehearse database recovery

The [disaster recovery drill](docs/RECOVERY.md) backs up two signed purchases, removes the temporary live database and restores to a fresh file. It checks that a duplicate capture stays ignored and a lost order response can be reconciled without a second order. No Razorpay credentials are needed.

```sh
uv run --locked python -m src.recovery_drill
```

With a [disposable PostgreSQL server](docs/DATABASES.md#compare-both-engines-without-provider-keys), add `--postgres` to drop the original test database and recover into a new one. [PostgreSQL recovery](docs/RECOVERY.md#postgresql-backup-and-recovery) runs in Docker on every PR.

The JSON result includes backup, restore and end-to-end recovery times. See [scheduled backups](docs/RECOVERY.md#create-and-schedule-backups) and [the restore procedure](docs/RECOVERY.md#restore-in-isolation) before using an existing database.

## Watch a recovery in Grafana

A refused checkout and a successful order can both return HTTP 200. Watch the decisions alongside HTTP status, request latency and payment retries in a local stack. Docker Compose runs signed scenarios against a simulated Razorpay adapter. No keys or `.env` file are needed.

```sh
docker compose -f compose.observability.yml up --build -d
```

Open [Grafana](http://127.0.0.1:3000) and allow about 30 seconds for the charts to populate. Each cycle deliberately loses one order response. **Execution failures** and **Orders recovered** should rise together. Choose **Explore traces** to inspect individual requests in Jaeger.

[![Grafana showing checkout decisions, duplicate payment events, HTTP status and p95 latency from the local simulator](docs/images/grafana.png)](docs/OBSERVABILITY.md)

See the [observability guide](docs/OBSERVABILITY.md) for trace IDs, metrics access and configuration. Stop the demo and remove its data with `docker compose -f compose.observability.yml down -v`.

## Failure scenarios

| What goes wrong | How the gateway responds | Test |
| --- | --- | --- |
| Two requests arrive together | A unique database reservation lets one through | [Parallel checkout](tests/integration/test_routes.py) |
| The Agent token expires in the queue | The worker refuses the request and releases the unused reservation | [Expiry at dispatch](tests/unit/test_checkout.py) |
| The provider may have received a request | The reservation stays in place for manual reconciliation | [Ambiguous timeout](tests/unit/test_checkout.py) |
| A capture arrives before the order ID is saved | A possible pending match requests redelivery. Only the exact saved ID can update payment state | [Early delivery](tests/integration/test_webhooks.py) |
| An Audit write fails during capture | The payment update and event claim roll back together | [Atomic rollback](tests/integration/test_webhooks.py) |
| The process dies after the provider accepts an order | The reservation blocks another POST. Reconciliation can recover the original order ID | [Process recovery](tests/integration/test_crash_recovery.py) |
| SQLite stays busy or runs out of space | The API returns HTTP 503 with `storage_unavailable`. Check the original receipt before resubmitting checkout | [Storage recovery](docs/TROUBLESHOOTING.md#process-exit-or-storage-failure) |

Run the recovery tests locally with no provider credentials.

```sh
uv run --locked --extra dev pytest -q tests/integration/test_crash_recovery.py
```

The tests kill a child process at nine points in checkout and payment processing. The simulated provider stays alive in the parent, so a second order request is observable. A separate test limits a temporary SQLite database to its current size to exercise a full database without filling the host disk. These tests cover process termination on an intact filesystem. They do not simulate power loss.

The [checkout repair notes](docs/MEMORY.md#27-december-2026--checkout-repair) explain why 144 passing tests missed a first-boot failure.

## Run against Razorpay test mode

1. Copy `.env.example` to `.env`. Replace every credential placeholder. Use only an `rzp_test_` key ID and its matching secret. Configure a separate webhook secret and two different random values for `API_KEY` and `AUDIT_ADMIN_API_KEY`. Keep all three secrets private. For each random value, run `python -c "import secrets; print(secrets.token_hex(32))"` locally.
2. Start the API with `uv run --locked uvicorn src.main:app --host 127.0.0.1 --port 8000 --no-access-log` or `docker compose up --build --wait`. Visit [health](http://127.0.0.1:8000/health) and [interactive API docs](http://127.0.0.1:8000/docs).
3. In a second terminal, use the same checkout and configuration. The following command requests **one Razorpay test order** through the server on localhost.

```sh
uv run --locked python -m src.demo --razorpay-test
```

Order creation leaves payment pending. To observe a real test payment, complete the order through a Razorpay test Checkout integration. Configure the test dashboard to send `payment.captured` and `payment.failed` to a reachable HTTPS endpoint forwarding to `POST /webhooks/razorpay`. Only expose the webhook path. Check the Mandate again for `payment_status` and `last_payment_id`. The CLI never submits a synthetic capture to a running server.

Local development creates `data/acit.db`. Compose uses the named volume `acit-data` so the non-root container can write SQLite on first boot. An older host `./data` directory stays intact and separate. Back up old data before migrating any test records. Use a fresh database for this demo because older builds did not store Razorpay order IDs.

## Recover a lost order response

If checkout reports `executor_failure` or the connection drops, keep the original Mandate ID. The trusted Merchant can call `POST /v1/mandates/{mandate_id}/reconcile` with its `X-API-Key`. The following example uses the same environment as the server.

```python
import httpx
from src.config import settings

mandate_id = input("Original Mandate ID: ")
response = httpx.post(
    f"http://127.0.0.1:8000/v1/mandates/{mandate_id}/reconcile",
    headers={"X-API-Key": settings.API_KEY},
    timeout=35,
    trust_env=False,
)
print(response.status_code, response.json())
```

The Gateway reads Razorpay twice, first by receipt and then by ID. A verified match restores the mapping and returns `reconciled`. A repeat returns `already_recorded` from the database. Neither result confirms payment. A signed webhook still has to arrive.

If no unique match can be confirmed, the reservation stays blocked. Check the test dashboard before authorizing any new attempt. For a legacy reservation without a saved attempt marker, independently verify the receipt and supply `expected_order_id` as a query parameter. See [reconciliation outcomes](docs/SPEC.md#order-reconciliation) and the [lost-response test](tests/integration/test_reconciliation.py).

## Integrate an Agent

The trusted Merchant backend keeps `API_KEY` and adds it as `X-API-Key`. The Agent supplies its signed request and public key. Never give an untrusted Agent the Merchant or Audit key. The [working client](src/demo.py) acts out the separate roles in one process.

| Step | API | Behavior |
| --- | --- | --- |
| Discover | `GET /v1/catalog?merchant_id=m_test` | Read actual offers and discount limits |
| Register | `POST /v1/agents` | Enroll a P-256 public key once |
| Authorize | `POST /v1/mandates/store` | Store approved bounds against a registered Agent |
| Preview | `POST /v1/checkout/propose` | Check the Proposal without creating an order |
| Execute | `POST /v1/envelopes` or `POST /v1/checkout/execute` | Require the Merchant key and Agent bearer token |
| Withdraw | `POST /v1/mandates/revoke` or `POST /v1/agents/{agent_id}/denylist` | Block subsequent spending |
| Verify | `GET /v1/audit?mandate_id=…` | Verify the global chain and return the selected entries |
| Export | `GET /v1/audit/export` | Require the separate Audit admin key |

The [API contract](docs/SPEC.md) describes the signed fields. The AP2, TAP, P3P and UAP names select project-specific envelope mappings. This prototype makes no claim of full protocol conformance.

## Verify changes

```sh
uv sync --locked --extra dev
uv run --locked --extra dev pytest -q --cov=src --cov-fail-under=80
uv run --locked --extra dev ruff check src tests observability scripts/vocab_check.py
uv run --locked --extra dev mypy src
uv run --locked --extra dev bandit -q -r src
uv run --locked python scripts/vocab_check.py
uv build
```

The chaos tests interrupt the Razorpay adapter before dispatch. A confirmed pre-dispatch failure permits one retry. A lost network response could mean that the provider created the order. The gateway keeps the reservation in that case. Use the [recovery endpoint](#recover-a-lost-order-response) before authorizing another attempt.

The [architecture](docs/ARCHITECTURE.md) explains the gates, database transactions and audit limits. See [security guidance](SECURITY.md) for private reporting. ACIT began as a project for the Razorpay AI Buildathon and continues as an independent student project.
