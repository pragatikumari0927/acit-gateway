# Working on ACIT Gateway

ACIT is a single-Merchant test-mode service. A software Agent signs a cart. A trusted Merchant registers keys and stores User-approved spending limits. The Gateway decides whether it may create one Razorpay test order. A later, signed payment event records the outcome.

## Start here

Read the [glossary](CONTEXT.md), [architecture](ARCHITECTURE.md), [HTTP contract](SPEC.md) and [decisions](adr/). Check the implementation and its tests before changing behavior. The [project brief](PRD.md) and [phases](PHASES.md) preserve the original Buildathon requirements. The competition is over.

Run `uv run --locked python -m src.demo` for a credential-free example. It uses temporary keys and SQLite, simulates provider HTTP and payment events, and verifies the Audit chain. It makes no external order request.

## Where to make changes

| Concern | Entry point | Check |
| --- | --- | --- |
| HTTP authentication, Agent registration and revocation | [Dependencies](../src/api/dependencies.py) and [routes](../src/api/routes/) | [Route tests](../tests/integration/test_routes.py) |
| Envelope parsing, signature binding, Guardrails and execution | [Checkout](../src/services/checkout.py) | [Checkout tests](../tests/unit/test_checkout.py) |
| Order reservations, expiry and Agent denial | [Vault](../src/services/vault.py) | [Vault tests](../tests/unit/test_vault.py) |
| Recovery after a lost response | [Reconciliation](../src/services/reconciliation.py) | [Recovery tests](../tests/integration/test_reconciliation.py) |
| Verified payment events and redelivery | [Webhook handler](../src/main.py) and [application](../src/services/webhook_apply.py) | [Webhook tests](../tests/integration/test_webhooks.py) |
| SHA-256 chain and verified export | [Audit](../src/services/audit.py) | [Audit tests](../tests/unit/test_audit.py) |
| PostgreSQL, migrations and cross-engine checks | [Schema](../src/db/schema.py) and [import](../src/migrate.py) | [Operator guide](DATABASES.md), [live tests](../tests/integration/test_postgres.py) and [CI](../.github/workflows/postgres.yml) |
| SQLite writer scheduling and startup | [Database helpers](../src/db/core.py) | [Concurrent storage tests](../tests/integration/test_sqlite_writers.py) |
| SQLite and PostgreSQL backup, restore and loss of the source database | [Backup CLI](../src/backup.py) and [recovery drill](../src/recovery_drill.py) | [Storage tests](../tests/integration/test_backup.py), [PostgreSQL tests](../tests/integration/test_postgres.py) and [operator guide](RECOVERY.md) |
| Offline transaction explorer | [Generator](../src/dashboard.py) and [viewer](../src/static/dashboard.js) | [Snapshot](../tests/integration/test_dashboard.py) and [browser](../tests/browser/dashboard.py) |
| Multiple Gateway processes on one PostgreSQL database | [Process harness](../src/instances.py) | [Restart and replay tests](../tests/integration/test_instances.py) and [Docker scenarios](BENCHMARKS.md#multi-instance-concurrency) |
| Offline performance and concurrency | [Benchmark](../src/benchmark.py) and [SDK simulator](../src/offline.py) | [CLI tests](../tests/integration/test_benchmark.py), [Docker workload](BENCHMARKS.md) and [paired comparison](../scripts/check_performance.py) |
| HTTP metrics, structured logs and tracing | [Instrumentation](../src/observability.py) and [local stack](OBSERVABILITY.md) | [HTTP tests](../tests/integration/test_observability.py) and [Compose smoke test](../tests/browser/observability.py) |
| Provider faults | [Executor](../src/services/executor.py) | [Chaos tests](../tests/chaos/) |

## Change discipline

- Follow the [principles](SOUL.md) and [coding rules](RULES.md). Use the domain names from the glossary. Keep Pydantic models at the service boundaries and inject the database and SDK client.
- Confirm intent for changes to the Money path. Reproduce a defect with a failing test through a public interface, then make the smallest correction that passes.
- Keep all gates deterministic and defensive. Never add an LLM to authorization, execution or Audit. Use test credentials only and never expose secrets in logs, commits or issues.
- Run the [verification commands](../README.md#verify-changes). Use temporary databases and stub provider HTTP. Exercise the actual SDK when checking packaging or startup.
- Record material decisions and tested behavior in [project memory](MEMORY.md). Use conventional commits. Only push, merge or publish with explicit authorization.

See [troubleshooting](TROUBLESHOOTING.md), [agent setup](AGENT-SETUP.md), [domain guidance](agents/domain.md), [issue tracking](agents/issue-tracker.md) and [triage labels](agents/triage-labels.md).
