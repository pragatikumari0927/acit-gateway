# Troubleshooting ACIT Gateway

Start with the [offline demo](../README.md#run-the-demo) from the repository root. It needs no credentials, running server or local database. The first installation needs network access. The final line should confirm five verified Audit events. A simulated capture proves the local flow only.

## Environment and setup

| Symptom | Check |
| --- | --- |
| Dependency resolution fails | Run `uv lock --check` and `uv sync --locked --extra dev --python 3.13`. Check that the manifest and lockfile came from the same commit. Avoid reinstalling old dependency pins from historical reports |
| The API fails at startup | Use the [test-mode guide](../README.md#run-against-razorpay-test-mode). Set every required variable locally. The test key ID starts with `rzp_test_` and the Merchant and Audit keys must differ |
| SQLite cannot open the database | Check parent-directory permissions and the configured path. Local runs default to `data/acit.db`. The non-root container uses a named volume at `/app/data` |
| Old records are missing in Docker | Compare the active volume with any older host bind mount. Back up both before migrating data. Older builds did not record the provider order ID. Use a fresh database for the demo |
| Container health fails | Check `docker compose ps`, then `docker compose logs app` locally. Confirm the Catalog is present, port 8000 is available and the app can write to its volume. Redact credentials before sharing logs |

## Checkout decisions

Check both the HTTP status and `allowed`. A policy Refusal returns HTTP 200. The [contract](SPEC.md#5-http-contract) describes request fields and credentials.

| Result | Next step |
| --- | --- |
| 401 on a Merchant operation | Send the Merchant credential in `X-API-Key`. Full Audit exports require the distinct Audit credential |
| 422 registering an Agent | Use an ID that fits one URL segment and a P-256 public key in PEM format |
| `invalid_signature` | Check the registered key, `kid`, `sub`, expiry and the exact signed Mandate and Proposal. A token can expire while waiting for a worker. The Agent can sign a fresh request if the Mandate remains valid |
| `mandate_invalid` | Check that stored bounds match the envelope and that the Mandate and Agent remain authorized |
| `idpi_detected` | Inspect envelope and Proposal fields for hidden instructions or invisible characters. See the [Firewall decision](adr/0004-refuse-invisible-characters.md) |
| `over_limit` or a Catalog mismatch | Compare SKU, quantities, unit amounts and discounts in paise. Stay within the approved bounds |
| `executor_failure` or `order_already_requested` | Stop automatic resubmission. Try [order reconciliation](SPEC.md#order-reconciliation) and check the original receipt in the test dashboard. A lost response can leave an order at the provider |
| 409 on verified Audit export | Preserve the database and investigate the failed chain before trusting the export |

## Process exit or storage failure

An interrupted request or HTTP 503 with `storage_unavailable` leaves the caller uncertain about the outcome. An order can reach the provider before the Gateway saves its ID. Do not automatically repeat checkout or clear the reservation.

1. Restore free space or resolve the competing writer. If the Gateway exited, reopen the same SQLite database and volume. Keep the database and its WAL files together.
2. For an interrupted checkout, use the [reconciliation endpoint](SPEC.md#order-reconciliation) with the original Mandate ID. A verified match restores the mapping. If the lookup returns `order_not_found`, leave the reservation in place. Even a crash between committing the reservation and sending the request can produce this result. Investigate the original receipt before taking further action.
3. For an interrupted payment notification, redeliver the same signed event after the mapping is available. An uncommitted claim rolls back with the payment and Audit entry. A committed claim returns `already_processed`.
4. Check the stored payment status and the verified [Audit export](SPEC.md#5-http-contract). A successful reconciliation establishes the order ID only. It cannot confirm payment.

If the database or volume is lost, [restore a verified snapshot in isolation](RECOVERY.md#restore-in-isolation). Keep checkout blocked until all newer reservations, payments and revocations have been accounted for.

## Payment notifications

Order creation leaves a payment pending. The server needs a signed test event for that order. The offline demo uses its own temporary database.

- **400 or 401** means the Razorpay signature is missing or invalid. Use the webhook secret and preserve the exact request bytes.
- **503 with `order_pending`** means a payment may have arrived before the matching order ID was stored. The claim is rolled back for redelivery. If this persists, reconcile pending receipts. The same amount alone never identifies an order.
- **`not_applied`** means the event could not update a Mandate. Check the event type, recorded provider order ID, amount, currency and current state. A late failure cannot undo a capture.
- **`already_processed`** means the event ID is already present. The deduplication table survives restarts on the same SQLite file. Inspect [webhook tests](../tests/integration/test_webhooks.py) for examples.

## Tests and CI

Run [local checks](../README.md#verify-changes). Keep test databases isolated. Reset dependency overrides and cached services between tests as in the [integration fixtures](../tests/integration/test_webhooks.py).

The [test workflow](../.github/workflows/test.yml) checks code quality, coverage and Docker. Its health request reaches the running server. The in-container demo uses a separate temporary database. The [packaging workflow](../.github/workflows/release.yml) builds a wheel and source distribution on pull requests. Publishing runs only for version tags.

## Optional editor tools

See [agent setup](AGENT-SETUP.md) for missing maintainer folders, hook denials and mirror checks. On Windows, broken local junctions can interfere with recursive scans. Prefer `git ls-files` and avoid bulk removal of linked directories. Previous workstation-specific diagnoses are preserved in [the September guidance](https://github.com/pragatikumari0927/acit-gateway/blob/912cce95f60552f7d0d38b773b2a306ba8136a88/docs/TROUBLESHOOTING.md).

For suspected security issues use [private reporting](../SECURITY.md). For other bugs include the commit, Python version, a redacted reproduction and the expected result.
