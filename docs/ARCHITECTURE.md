# ACIT Gateway architecture

ACIT is a single-merchant test-mode gateway. The Merchant service is trusted to register Agent public keys and store User-approved Mandates. The Agent signs a Proposal and its Mandate on the client. The demo plays both roles locally using temporary keys.

## Checkout

```mermaid
flowchart TD
    Request["Merchant key and Agent request"] --> Firewall["C4 · Check envelope"]
    Firewall --> Parser["C1 · Parse Mandate"]
    Parser --> Vault["C3 · Check stored bounds and ES256 JWT"]
    Vault --> Policy["C5 · Evaluate Proposal"]
    Catalog["C2 · Merchant Catalog"] --> Policy
    Policy --> Reserve["Reserve one order per Mandate"]
    Reserve --> Adapter["Razorpay Orders SDK"]
    Chaos["C7 · Pre-dispatch test fault"] -.-> Adapter
    Adapter --> Save["Save provider order ID"]
    Save --> Audit["C6 · Append Audit event"]
    Firewall & Parser & Vault & Policy & Reserve & Adapter --> Refuse["Coded Refusal"]
    Refuse --> Audit
```

Both execution routes use [run_execute](../src/services/checkout.py). The Agent token must identify the registered public key. Its signed fields must agree with the immutable Mandate and the submitted Proposal. Only the Merchant service holds the API key. The separate Audit key permits full export.

The Firewall rejects IDPI patterns in envelope keys and values. It also screens the Proposal during evaluation. The [invisible character decision](adr/0004-refuse-invisible-characters.md) documents the soft-hyphen exception. The checks are deterministic heuristics and can miss unfamiliar phrasing.

Guardrails check expiry, revocation, Agent denial, SKU membership, unit prices, combined quantity by SKU, discount limits, total and display copy. C8 covers dark patterns in [policy tests](../tests/unit/test_policy.py). Inventory is a static per-request limit. This service has no stock ledger or User consent UI.

## Order and payment lifecycle

```mermaid
flowchart TD
    Ready["Approved Mandate"] --> Pending["Durable reservation"]
    Pending -->|Confirmed unsent after retry| Ready
    Pending -->|Response uncertain| Reconcile["Read Razorpay by receipt and ID"]
    Reconcile -->|Verified match| Created
    Reconcile -->|Unresolved| Hold["Keep reservation"]
    Pending -->|Valid order response| Created["Record order ID"]
    Created -->|Signed failure| Failed["Payment failed"]
    Created -->|Signed capture| Captured["Payment captured"]
    Failed -->|Later signed capture| Captured
```

- A unique Mandate ID reserves the attempt before contacting Razorpay. Parallel submissions and replays cannot start another order. The ID also serves as the provider receipt.
- The worker checks the JWT and Mandate expiries immediately before each attempt. Only a confirmed pre-dispatch fault is retried once. Timeouts after dispatch, server errors and malformed responses leave the reservation in place. There is no distributed transaction with Razorpay. The [recovery service](../src/services/reconciliation.py) reads provider state without holding database locks. If the response is inconclusive the reservation stays blocked.
- The gateway validates the order ID, amount and INR currency. The payment webhook looks up the locally recorded order, checks amount and currency, and ignores client-supplied notes for attribution.
- The webhook handler authenticates the raw bytes before parsing. It uses the Razorpay event ID when available and otherwise the event type and payment ID. The database commits the event claim, payment state and Audit append together. If storage fails, a redelivery can retry. A missing order ID with a pending reservation for the same INR amount returns HTTP 503 and rolls back the claim. An unrelated event for the same amount may also be delayed. The amount alone can never authorize a payment update. Captured payments cannot regress to failed.
- The HTTP checkout path creates an order only. A separate Razorpay test Checkout and a signed provider event confirm payment. The offline CLI simulates this external sequence.

## Order recovery

Overlapping reconciliation requests with the same Vault, Mandate ID and optional expected order ID share one operation within a FastAPI lifespan. The first request reads the Vault, checks the exact receipt and provider ID, then commits the order binding and Audit entry. Other callers receive `already_recorded` only after successful completion. A caller with a different confirmation runs its own checks. No database lock is held during the provider lookup.

An HTTP disconnect does not cancel shared work. Shutdown waits for it before closing the database. A failed provider lookup produces one Refusal event for the attempted lookup. All callers joining it receive the same failure, and a later retry starts fresh. No completed result is cached. Separate processes can still issue concurrent reads. The [Vault](../src/services/vault.py) rechecks the stored amount, attempt marker and order binding inside the transaction in every process.

## Audit and storage

Both databases contain `agents`, `mandates`, `denylist`, `checkout_orders`, `checkout_attempts`, `idempotency_keys` and `audit`. The [schema revision](../src/db/schema.py) lives in `acit_schema`. SQLite initializes on startup. PostgreSQL requires [explicit migration](DATABASES.md). Local runs use `data/acit.db`. Compose mounts a named volume at `/app/data`.

PostgreSQL uses READ COMMITTED and up to five asyncpg connections per process. A reservation takes a shared advisory lock on the Agent key before checking denial and locks the Mandate against revocation. Denylisting takes the corresponding exclusive lock. Concurrent payment events lock the target Mandate row before reading payment state. A distinct transaction-scoped advisory lock serializes Audit appends, including genesis. The next statement reads the committed tail, and a unique identity column records append sequence independently of timestamps. The lock stays held through commit. Sequence gaps after rollback are harmless. A single global chain still limits write throughput.

SQLite allows one writer at a time. Each shared async engine has a [writer queue](../src/db/core.py). Vault changes, standalone Audit appends and webhook claims take their turn before borrowing a connection and release it after commit or rollback. An Audit append inside another transaction reuses the existing session. Provider calls run outside the queue. Reads use the pool directly and can observe the last committed state while a write is open.

For file-backed SQLite, the Gateway reserves one of its five connections for a dedicated writer thread. Order reservation, order binding with Audit, payment application with its event claim and Audit, and standalone Audit appends each run through commit or rollback on that thread. This keeps an open transaction from waiting for the request loop between statements. The worker runs only database work and stays independent of threads making provider calls. It starts on demand and shuts down when the engine is disposed.

Reads, setup, administrative writes and callers that supply their own async session use up to four aiosqlite connections. Both pools use the same SQLite settings and share the writer queue. An in-memory database keeps one connection for all sessions so a reader cannot roll back an open payment claim. An externally supplied engine retains its own connection setup.

Cancelling a queued request takes it out of line. For a running worker the Gateway waits for the transaction to finish before admitting the next writer. The worker rolls back if it observes cancellation before starting work or at the final check after flushing the writes. Once commit starts, cancellation cannot undo it. The order binding and event ID still protect retries.

The queue is local to one engine and event loop. SQLite locking, transactions and uniqueness constraints remain responsible for correctness across processes. Each service checks for existing tables once, even if several requests arrive together. Only initialization or an upgrade requires the writer queue. A new service instance checks again so it can open a legacy database. [Integration tests](../tests/integration/test_sqlite_writers.py) cover first reads, cancellation, rollback and independent databases.

A successful warm signed checkout borrows a connection four times. The Vault reads the stored Mandate with the registered Agent key, then checks current eligibility and policy bounds together. After the reservation insert acquires the SQLite write lock, the Vault checks the stored authority, expiry, revocation, denylist and captured state again. No database connection stays open across the provider request.

New reservations and random attempt markers commit together. The marker lives in a separate table so existing databases can upgrade without rewriting earlier rows. For checkout and recovery, one conditional update matches the Mandate ID, original amount, attempt marker and empty order ID. Only the winner appends Audit, in the same transaction. A failed match reads the current reservation under that write lock to distinguish a replay, a conflict and a stale attempt. Repeating the same binding adds no duplicate entry. A different ID cannot replace the first. [Legacy recovery](SPEC.md#order-reconciliation) requires operator confirmation.

A standalone append takes the SQLite write lock before reading the tail. A webhook append uses the existing writer transaction. Entries are read in insertion order, independent of clock resolution. The initial previous hash is 64 zeroes. Each entry hashes the previous hash followed by the canonical JSON described in [audit.py](../src/services/audit.py).

Verified reads check the same snapshot they return. A broken link or changed field returns HTTP 409. This is a tamper-evident local log. With no external checkpoint it cannot prove that a tail was never removed or the entire database replaced.

The [backup CLI](RECOVERY.md) pins a SQLite read snapshot while copying committed pages, including the WAL. It changes journal mode only on the copy. Both backup and restore validate private staging files before linking them into place. They share the Audit verifier with the HTTP export and inspect the schema before startup can recreate missing tables. A restore always uses a fresh path. Traffic stays under operator control because newer reservations and revocations can be absent from an older snapshot.

## Offline transaction explorer

The [dashboard command](../src/dashboard.py) starts an isolated FastAPI app with temporary credentials and SQLite. It submits signed Proposals, intercepts the installed SDK at its HTTP transport, simulates payment notifications and reads the full verified Audit export. The command removes the temporary database and embeds the export in a standalone HTML file. There is no dashboard route on the Gateway.

The [viewer](../src/static/dashboard.js) recomputes the hash of every entry in insertion order with Web Crypto. It checks each link from genesis before grouping or filtering entries. A failed import clears the displayed rows. The check establishes internal consistency only. It cannot authenticate the file or detect removal of its tail without an independent checkpoint.

The summary covers the entire export. Each row groups the events for one Mandate. A later Refusal cannot erase a matching payment. An order ID without a payment event is pending. Incomplete legacy records can require review. A dash means the amount cannot be established. The captured value uses only matched INR payments and is unavailable if a capture cannot be attributed. Never share a private Audit export in a public report.

## Development references

- [Run the demo and server](../README.md)
- [HTTP and signature contract](SPEC.md)
- [Glossary](CONTEXT.md) and [decision records](adr/)
- [Test-mode security guidance](../SECURITY.md)
