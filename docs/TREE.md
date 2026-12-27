# Repository guide

Use `git ls-files` for the complete tracked inventory. These are the main starting points in a fresh clone.

| Area | Files |
| --- | --- |
| Run and reproduce | [Walkthrough](../README.md), [demo](../src/demo.py), [dependencies](../pyproject.toml), [lockfile](../uv.lock) |
| Server | [FastAPI app, webhook and optional MCP Catalog](../src/main.py), [routes](../src/api/routes/), [dependencies](../src/api/dependencies.py), [configuration](../src/config.py) |
| Domain | [Mandate and Protocol](../src/models/mandate.py), [Proposal](../src/models/proposal.py), [Catalog data](../catalogs.json) |
| Authorization | [Checkout](../src/services/checkout.py), [Firewall](../src/services/firewall.py), [parser](../src/services/protocol_parser.py), [Vault](../src/services/vault.py), [Guardrails](../src/services/policy.py), [JWT helpers](../src/utils/crypto.py) |
| Orders and reconciliation | [SDK adapter](../src/services/executor.py), [webhook application](../src/services/webhook_apply.py), [deduplication](../src/services/idempotency.py), [Audit](../src/services/audit.py), [SQLite schema](../src/db/models.py) |
| Tests | [Unit](../tests/unit/), [integration](../tests/integration/), [chaos](../tests/chaos/), [fixtures](../tests/fixtures/) |
| Delivery | [Dockerfile](../Dockerfile), [Compose](../docker-compose.yml), [GitHub Actions](../.github/workflows/) |
| Engineering context | [Architecture](ARCHITECTURE.md), [contract](SPEC.md), [glossary](CONTEXT.md), [decisions](adr/), [agent instructions](AGENTS.md), [optional tools](AGENT-SETUP.md) |

Local editor settings, installed environments, generated reports, databases and secrets can differ across machines. See [troubleshooting](TROUBLESHOOTING.md) for setup issues.
