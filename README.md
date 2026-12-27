# ACIT Gateway

A Razorpay AI Buildathon prototype for agent-initiated commerce in **test mode**. A Merchant stores a User-approved spending limit. An Agent signs a specific cart with its ES256 key. The gateway either creates one Razorpay test order or returns a reason for refusing it.

The gateway makes every decision in deterministic Python. The Agent runs outside the gateway. No LLM, private signing key or card details enter the checkout service.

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

## Run against Razorpay test mode

1. Copy `.env.example` to `.env`. Replace every credential placeholder. Use only an `rzp_test_` key ID and its matching secret. Configure a separate webhook secret and two different random values for `API_KEY` and `AUDIT_ADMIN_API_KEY`. Keep all three secrets private. For each random value, run `python -c "import secrets; print(secrets.token_hex(32))"` locally.
2. Start the API with `uv run --locked uvicorn src.main:app --host 127.0.0.1 --port 8000` or `docker compose up --build --wait`. Visit [health](http://127.0.0.1:8000/health) and [interactive API docs](http://127.0.0.1:8000/docs).
3. In a second terminal, use the same checkout and configuration. The following command requests **one Razorpay test order** through the server on localhost.

```sh
uv run --locked python -m src.demo --razorpay-test
```

Order creation leaves payment pending. To observe a real test payment, complete the order through a Razorpay test Checkout integration. Configure the test dashboard to send `payment.captured` and `payment.failed` to a reachable HTTPS endpoint forwarding to `POST /webhooks/razorpay`. Only expose the webhook path. Check the Mandate again for `payment_status` and `last_payment_id`. The CLI never submits a synthetic capture to a running server.

Local development creates `data/acit.db`. Compose uses the named volume `acit-data` so the non-root container can write SQLite on first boot. An older host `./data` directory stays intact and separate. Back up old data before migrating any test records. Use a fresh database for this demo because older builds did not store Razorpay order IDs.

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
uv run --locked --extra dev pytest -q --cov=src
uv run --locked --extra dev ruff check src tests
uv run --locked --extra dev mypy src
uv run --locked --extra dev bandit -q -r src
uv run --locked python scripts/vocab_check.py
uv build
```

The chaos tests interrupt the Razorpay adapter before dispatch. A confirmed pre-dispatch failure permits one retry. A lost network response could mean that the provider created the order. The gateway keeps the reservation in that case. Reconcile the receipt in the Razorpay test dashboard before authorizing another attempt.

The [architecture](docs/ARCHITECTURE.md) explains the gates, SQLite transactions and audit limits. See [security guidance](SECURITY.md) for private reporting. This student project is independent of Razorpay and handles no live funds.
