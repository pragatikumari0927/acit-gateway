# ACIT Gateway

[![Tests and Docker](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/pragatikumari0927/acit-gateway/actions/workflows/test.yml)

**A checkout gateway for software agents, built with FastAPI, SQLite and Razorpay test mode.** A User approves ₹199 for one item. What happens if an Agent changes the price, submits twice, or loses the order response?

ACIT checks the signed cart against the Merchant’s Catalog and the User’s spending limit. It reserves one order per Mandate before contacting Razorpay. A signed webhook confirms payment separately.

The Agent runs outside the gateway and keeps its private signing key. Deterministic Python checks the request. The gateway handles no card details or live funds.

[Architecture](docs/ARCHITECTURE.md) · [HTTP contract](docs/SPEC.md) · [Failure scenarios](#failure-scenarios)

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

## Failure scenarios

| What goes wrong | How the gateway responds | Test |
| --- | --- | --- |
| Two requests arrive together | A unique SQLite reservation lets one through | [Parallel checkout](tests/integration/test_routes.py) |
| The Agent token expires in the queue | The worker refuses the request and releases the unused reservation | [Expiry at dispatch](tests/unit/test_checkout.py) |
| The provider may have received a request | The reservation stays in place for manual reconciliation | [Ambiguous timeout](tests/unit/test_checkout.py) |
| A capture arrives before the order ID is saved | A possible pending match requests redelivery. Only the exact saved ID can update payment state | [Early delivery](tests/integration/test_webhooks.py) |
| An Audit write fails during capture | The payment update and event claim roll back together | [Atomic rollback](tests/integration/test_webhooks.py) |

The [checkout repair notes](docs/MEMORY.md#27-december-2026--checkout-repair) explain why 144 passing tests missed a first-boot failure.

## Run against Razorpay test mode

1. Copy `.env.example` to `.env`. Replace every credential placeholder. Use only an `rzp_test_` key ID and its matching secret. Configure a separate webhook secret and two different random values for `API_KEY` and `AUDIT_ADMIN_API_KEY`. Keep all three secrets private. For each random value, run `python -c "import secrets; print(secrets.token_hex(32))"` locally.
2. Start the API with `uv run --locked uvicorn src.main:app --host 127.0.0.1 --port 8000` or `docker compose up --build --wait`. Visit [health](http://127.0.0.1:8000/health) and [interactive API docs](http://127.0.0.1:8000/docs).
3. In a second terminal, use the same checkout and configuration. The following command requests **one Razorpay test order** through the server on localhost.

```sh
uv run --locked python -m src.demo --razorpay-test
```

Order creation leaves payment pending. To observe a real test payment, complete the order through a Razorpay test Checkout integration. Configure the test dashboard to send `payment.captured` and `payment.failed` to a reachable HTTPS endpoint forwarding to `POST /webhooks/razorpay`. Only expose the webhook path. Check the Mandate again for `payment_status` and `last_payment_id`. The CLI never submits a synthetic capture to a running server.

Local development creates `data/acit.db`. Compose uses the named volume `acit-data` so the non-root container can write SQLite on first boot. An older host `./data` directory stays intact and separate. Back up old data before migrating any test records. Use a fresh database for this demo because older builds did not store Razorpay order IDs.

### Verify the Razorpay sandbox

For a one-time provider check, supply `RAZORPAY_TEST_KEY_ID` and `RAZORPAY_TEST_KEY_SECRET` from the same [Razorpay test account](https://razorpay.com/docs/payments/dashboard/account-settings/api-keys/) through a private environment. Keep them out of source code, shell history and issue comments. The command reads these two variables from the process environment. It uses temporary Merchant credentials, signing keys and SQLite storage.

```sh
uv run --locked python -m src.sandbox
```

Each run requests **one unpaid ₹199 test order**. The Gateway checks a signed cart, refuses a replay and verifies the Audit chain. The verifier reads the receipt and order ID back from Razorpay through the installed SDK and confirms that payment remains pending. This is an alternative to the interactive test-order command above. Running both creates two test orders. A failed check may already have reached Razorpay, so inspect the dashboard before retrying.

The [sandbox workflow](.github/workflows/razorpay-sandbox.yml) runs the same check in an isolated container. Configure the two names as [GitHub Actions secrets](https://github.com/pragatikumari0927/acit-gateway/settings/secrets/actions). If both dedicated secrets are absent, the workflow also recognizes the existing `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` pair when the ID starts with `rzp_test_`. A maintainer can dispatch the workflow from `main` with confirmation. Before merge, only a push to `verify/razorpay-sandbox` with `[verify-sandbox]` in the head commit message opts in. Review the exact revision before triggering it. Pull request tests use simulated HTTP and receive no provider credentials.

A successful run proves test order creation and readback. Completing payment in Checkout and receiving a signed event at a public HTTPS endpoint are separate checks.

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

The Gateway reads Razorpay twice, first by receipt and then by ID. A verified match restores the mapping and returns `reconciled`. A repeat returns `already_recorded` from SQLite. Neither result confirms payment. A signed webhook still has to arrive.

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
uv run --locked --extra dev ruff check src tests scripts/vocab_check.py
uv run --locked --extra dev mypy src
uv run --locked --extra dev bandit -q -r src
uv run --locked python scripts/vocab_check.py
uv build
```

The chaos tests interrupt the Razorpay adapter before dispatch. A confirmed pre-dispatch failure permits one retry. A lost network response could mean that the provider created the order. The gateway keeps the reservation in that case. Use the [recovery endpoint](#recover-a-lost-order-response) before authorizing another attempt.

The [architecture](docs/ARCHITECTURE.md) explains the gates, SQLite transactions and audit limits. See [security guidance](SECURITY.md) for private reporting. ACIT began as a project for the Razorpay AI Buildathon and continues as an independent student project.
