# Project Memory — ACIT Gateway

## 26 August 2026

### Project Started
- Context established
- Guidance files generated (`AGENTS.md`, `ARCHITECTURE.md`, `design.md`, `RULES.md`, `PHASES.md`, `MEMORY.md`) — all now in `docs/`

### Next Steps
- Begin Phase 1 (C1 and C3)

## 4 September 2026

### Phase 2.5 complete (policy, executor, v1 routes)
- Docs: CatalogItem in `design.md` / `SPEC.md` matches shipped percent `discount_bounds`; ARCHITECTURE C4 labels say refuse (soft hyphen normalised).
- Models: `AgentIdentity`, `AuditEntry` (mirrors `AuditRow`), `Proposal` (+ `merchant_id` for Catalog lookup), `PolicyResult.allowed`.
- `AgentIdentity.issuer` and `status` are API-only — not on `AgentRow`.
- C5 PolicyEngine first-failure-wins; C7 ChaosInjector with injected RNG; PaymentExecutor TEST MODE only, capture off by default.
- `/v1/catalog`, `/v1/mandates/*`, `/v1/checkout/*`, `/v1/audit/*`. Health and Razorpay webhook stay unprefixed.
- `pytest tests/ -q` → 85 passed. Coverage 88% (`--cov=src`; not a gate).
- Docker Compose skipped: Docker CLI 29.3.1 is installed, but the daemon is not running (`dockerDesktopLinuxEngine` pipe missing), so `/health` and `/` were not curled from a container.
- `scripts/vocab_check.py` flags substring `order` in `audit.py` (`order_by`), `chaos.py` (`razorpay_create_order`), and `firewall.py` (`reorder`). PaymentExecutor is not flagged because `rzp_test_` matches the checker's `test_` exclusion. Checker not edited.

### Flags
- No LLM on the money path. Razorpay test keys only.
- `AgentIdentity.issuer` / `status` are API-only (not persisted). `Proposal.merchant_id` is required for Catalog lookup and is not a DB column.
- Retry/chaos graceful-degradation path still open (PHASES Day 7 retry unchecked).

### September snapshot

Ground truth at commit `5e7719b` (`main`). Working tree dirty (execute pipeline + docs/skills uncommitted). `pytest -q` → **98 passed**.

- MemPalace re-indexed with project files and this log.
- Vocabulary Audit complete (CONTEXT vocabulary; `scripts/vocab_check.py` still flags `order` substrings).
- PyJWT kept (fastauth-py incompatible). ES256 via PyJWT + cryptography.
- SQLModel + aiosqlite in `src/db/` (evolution of ADR-004 SQLite; no new ADR file).
- Component status: C1 Parser ✅ C2 Catalog ✅ C3 Vault ✅ C4 Firewall ✅ C5 Policy ✅ C6 Audit ✅ C7 Chaos ✅ C8 dark-pattern tests ✅.
- C4 zero-width **fixed** (ADR-0004: refuse invisible chars; soft hyphen normalised). Do not persist the stale 36/37 / C4-failing brief.
- Execute pipeline: `run_execute` (Firewall → parsed Mandate → Guardrails → Vault → Money action → Audit). Checkout Refusals share `CheckoutExecuteResult` / `PolicyResult`. Vault/Audit process-cached; Razorpay client injected at DI.
- `SECURITY.md` at repo root. Docs canonical under `docs/` (CONTEXT, SPEC, DECISIONS, ARCHITECTURE, adr/).
- `providers.json`: mempalace + ai-memory + tavily enabled. `ai-memory` / `engram` CLIs not assumed present.

### September status (historical)
- Tests: **138 passed**. H2 durable idempotency is on `main` (`d3229a5`). H1 webhook apply: HMAC over raw bytes → claim → Mandate `payment_status` + Audit `webhook.apply` (`src/services/webhook_apply.py`). No new DB column. H3 MCP `list_catalog_items` now resolves through injected `CatalogService`; `merchant_id` required, unknown merchant is JSON-RPC `-32602`. H8 `run_execute` retries a transient executor fault (TimeoutError / ConnectionError / 5xx-shaped) exactly once with an injectable backoff; 4xx and unclassified faults refuse on the first attempt. Retried attempts carry `retried: true` in Audit metadata so a lost-response orphan order is reconcilable.
- Compose path: `tests/` is not in the image and `/app/data` is shadowed by the bind mount, so `_default_catalog_file()` gained a repo-root `catalogs.json` seed (last candidate, `COPY`d in the Dockerfile) and lifespan loads it so a missing Catalog fails at boot. Required secrets use `${VAR:?...}` so `up` fails with a named variable instead of a crash loop.
- Open: Phase 5 (README/video/form).
- Parked from H1 review: apply-then-complete transaction (contradicts persist-then-apply), `X-Razorpay-Event-Id` key change, Audit on every not-applied path, out-of-order timestamp compare.
- Next: one PR at a time; stop after each merge.

### Next steps
- Prove the Docker Compose path (`docker compose up --build`, healthcheck, `.env.example`).
- Phase 5 docs, demo video, Google Form submit.
- Freeze 4 Sep 2026; submit 5 Sep 2026.

### Backlog (out of current PR)
- ruff==0.1.0 is old; Phase 0 only cleared existing F401/F541/E402 so CI can gate. Bump later.
- FastAPI `Annotated[X, Depends()]` migration — B008 ignored in `[tool.ruff.lint]` until then.
- Dirty local `uv.lock` (SQLModel restage) — do not mix into CI PR.
- Dependabot volume — Phase 2.

## 27 December 2026 · Checkout repair

A clean install exposed two problems missed by 144 passing tests. Starting with no data directory stopped SQLite from opening its file. The pinned Razorpay SDK also failed to import because it required `pkg_resources`. The earlier HTTP tests skipped lifespan and replaced the entire executor. SQLite initialization now creates its parent, and the demo checks the installed SDK at the HTTP transport boundary.

The API now requires the Merchant credential. Spending also requires a registered ES256 Agent and a signed Mandate and Proposal. A durable reservation limits each Mandate to one order. Only confirmed pre-dispatch failures may be retried. The order ID links later signed payment events to the correct Mandate. Webhook claims, state changes and Audit append share one transaction.

Use [the run guide](../README.md) for current commands. The offline demo does not need an account. A real Razorpay test order, browser payment and external webhook delivery require test credentials and an accessible webhook endpoint.

Review reproduced three more cases. A worker could receive an expired request after waiting, an early payment event could be consumed before the order ID was saved, and some Agent IDs could not be used in the denylist URL. Regression tests cover initial and retry dispatch, early redelivery, deduplication and path-safe enrollment.

## Offline transaction explorer

The [explorer](../README.md#explore-the-audit-trail) replays six signed scenarios in an isolated process and consumes the same verified export as the API. The portable HTML rechecks the links locally and accepts local JSON files. [Browser checks](../tests/browser/dashboard.py) cover keyboard navigation, altered data, legacy records, mobile widths and export round trips. This supplies reproducible local evidence only. Provider verification remains separate.

## Offline performance and concurrency

The [benchmark](BENCHMARKS.md) and explorer share an isolated SDK transport. Each worker count gets a fresh SQLite file. Tests check individual response codes, stored payment IDs and Audit events before reporting timings. A separate 64-way stress run checks one order and one capture per Mandate, including recovery after a lost reply. CI checks correctness and records timings for comparison across runs.

## Concurrent recovery

A 64-way replay originally made 120 simulated provider reads. [Identical overlapping requests](ARCHITECTURE.md#order-recovery) now share one receipt search and one fetch by ID per process. Tests cover conflicting confirmations, a disconnected caller, failure followed by retry, and transaction rollback. The [Docker benchmark](BENCHMARKS.md) checks the exact read count as well as the single binding and payment update.

## SQLite contention

Concurrent checkout and webhook writes used pooled connections while waiting for SQLite. [Write sessions](../src/db/core.py) now queue per engine before taking a connection. Waiting tasks can be cancelled without consuming a connection. Each service shares its first schema check among concurrent readers and only queues for missing tables. The [comparison](BENCHMARKS.md#sqlite-write-contention) tracks throughput, median latency and tail latency separately. CI gates the [scheduling behavior](../tests/integration/test_sqlite_writers.py) independently of host speed.

## 28 December 2026 · Observing recovery

HTTP 200 can represent a successful order, a policy refusal or a lost provider response. The [Gateway dashboard](OBSERVABILITY.md) counts decisions separately. In the local demo one lost response, one early webhook retry and one successful reconciliation occur in each cycle. A trace covers a request, while the verified Audit chain records durable evidence across requests.

The Gateway owns a scoped OpenTelemetry exporter. FastAPI's automatic instrumentation can emit raw paths and queries through an ambient provider, so it stays off. Regression tests cover concurrent correlation, an injected Audit failure, error-span privacy and the absence of a second export path.

## Webhook amount validation

A signed payment with a floating-point amount could match integer paise on a saved order. An oversized integer could also fail during a pending order lookup. The Vault now checks the JSON type and SQLite range before either lookup. [Webhook tests](../tests/integration/test_webhooks.py) cover both paths, the JSON decoder limit, duplicate deliveries and a subsequent valid payment.

## Order reconciliation

A lost Orders response used to leave only a manual dashboard check. The Merchant can now reconcile by receipt and provider ID. New reservations save a correlation marker. Older reservations require an independently confirmed order ID. SQLite commits the mapping and its Audit event together. [Regression tests](../tests/integration/test_reconciliation.py) exercise SDK HTTP boundaries, redelivery, conflicting results and transaction failure.

## MCP Catalog replies

An unused JSON-RPC field previously appeared as `null`, which made the presence of `error` ambiguous. Separate response models and [Catalog tests](../tests/integration/test_mcp_catalog.py) keep success and error fields mutually exclusive and preserve request IDs.

## Checkout database work

The original warm success path used six connection checkouts and 14 SQL statements. The Vault now joins related reads and binds the provider order with a conditional update. Integration tests cap this path at four checkouts and eight statements. Capture uses five statements, including the Audit write. The tests also exercise withdrawal between policy and reservation, stale attempts and independent engines competing to bind the same order. The [paired measurements](BENCHMARKS.md#checkout-tail-latency) use a five-connection pool for file-backed SQLite.

## Performance comparisons

The Docker benchmark checks outcomes and records timings. A separate [workflow](../.github/workflows/performance.yml) compares the candidate and its first parent on one runner. Five pairs alternate execution order. Each workload and worker count has independent p95 and throughput checks. [Tests](../tests/unit/test_performance.py) cover outliers, threshold boundaries, incomplete data and process isolation. See the [benchmark notes](BENCHMARKS.md#automated-regression-detection) for the decision rules and limitations.

## SQLite transaction stalls

[Transaction timings](BENCHMARKS.md#sqlite-transaction-stalls) showed a file-backed writer waiting for the request loop between statements with the database locked. The Gateway now runs reservation, binding, verified payment and standalone Audit transactions on one dedicated worker per file engine. It preserves the five-connection limit and the existing async session APIs. [Storage tests](../tests/integration/test_sqlite_writers.py) exercise a blocked event loop, busy provider threads, cancellation during an insert, pool disposal and reuse. The [payment tests](../tests/integration/test_webhooks.py) still require rollback of both the claim and payment when Audit fails.

## Process recovery and SQLite faults

The [recovery suite](../tests/integration/test_crash_recovery.py) kills a spawned Gateway at explicit write, commit and provider boundaries. The parent retains simulated orders and reopens the same SQLite file. A committed reservation blocks another dispatch even when a receipt search finds nothing. A captured payment, its event claim and its Audit entry survive together or roll back together.

Real writer contention and a full database previously produced a generic HTTP 500. The API now recognizes busy, locked and full SQLite result codes and returns [a storage-specific 503](SPEC.md#results). Unrelated SQL errors still surface. [Recovery guidance](TROUBLESHOOTING.md#process-exit-or-storage-failure) separates order reconciliation from event redelivery.

## SQLite backup and disaster recovery

The [operator commands](RECOVERY.md) take online backups and restore them to new paths using separately retained SHA-256 receipts. The [storage suite](../tests/integration/test_backup.py) checks committed WAL data, competing restores, stale sidecars, schema damage, foreign keys and altered Audit rows. The [offline drill](../src/recovery_drill.py) removes the live directory and verifies both payment redelivery and pending order recovery. Snapshot age limits the recovered state. Post-snapshot activity needs independent reconciliation before checkout resumes.

## PostgreSQL and SQLite

SQLite stays the default. [Migrations](DATABASES.md) preserve unversioned SQLite data and support a verified, one-way import to empty PostgreSQL tables. The [live tests](../tests/integration/test_postgres.py) check concurrent installation, cross-pool Audit ordering, rollback, a blocked capture, revocation, denial and redelivery after a lock timeout. [Docker comparison](BENCHMARKS.md#sqlite-versus-postgresql) runs the same signed workloads on both stores with simulated payments. The SQLite performance regression gate remains independent.

## PostgreSQL disaster recovery

[Portable backups](RECOVERY.md#postgresql-backup-and-recovery) use a single PostgreSQL read snapshot and the same table transfer code as the verified importer. A blocked reader test proves that an Agent and denial committed together stay on the same side of the snapshot. The Docker drill removes the disposable source before restoring and checks payment redelivery, lost-reply reconciliation and the full Audit prefix. Cluster configuration and changes after the snapshot require separate recovery.

## Multiple Gateway processes

The [process test](BENCHMARKS.md#multi-instance-concurrency) observes PostgreSQL lock waiters from separate pools before releasing each round. It verifies one order per Mandate and one capture per payment even after all processes restart. Each process still performs its own two recovery reads. This test measures correctness under forced contention.
