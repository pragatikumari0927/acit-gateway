# ACIT Gateway Specification

## 1. Overview

The ACIT Gateway accepts a Protocol envelope from an Agent, verifies identity and Mandate bounds, sanitizes IDPI, enforces Merchant Guardrails, executes a Razorpay test-mode Money action or issues a Refusal, and writes an Audit event.

It is the inbound test-mode bridge for agentic commerce.

The original competition scope is recorded in the [project brief](PRD.md).

All money uses integer paise. All times use timezone-aware UTC. Refusal with a reason_code is a successful, auditable outcome.

No LLM participates in any gate or Money action.

## 2. Requirements

### 2.1 Functional Requirements

- Parse AP2, TAP, P3P, and UAP Protocol envelopes into one canonical Mandate.
- Authenticate the Merchant when registering Agents and storing Mandates. Verify an ES256 JWT from the Agent at checkout.
- Verify Mandate state: active, not expired, not revoked, not denylisted.
- Sanitize raw envelopes for IDPI and tool poisoning using deterministic rules before parsing.
- Enforce Guardrails on every Proposal against the Mandate and Catalog: amount, SKU allow-list, price match, discount bounds, no dark patterns.
- Create only Razorpay test orders after all gates pass. Reconcile signed payment events separately.
- Append an AuditEntry on every terminal path (allow or Refusal). The chain uses `hash = sha256(prev_hash || payload_json)`.
- Expose Catalog, health, envelope submission, and Audit query endpoints.
- Support revocation and denylist for Agents and Mandates.

### 2.2 Non-Functional Requirements

- Deterministic behavior only. No probabilistic or model-based decisions on the runtime path.
- Test-mode Razorpay keys exclusively. Zero live money.
- Reproducible runs via Docker.
- Verifiable audit chain on demand.
- Small public service interfaces. Tests exercise seams, not private SQL or helpers.
- Injected `db_path` and Razorpay client. No construction of infrastructure inside core services.

## 3. Architecture

### Request Flow

1. Agent sends Protocol envelope + ES256 JWT (kid == sub == agent_id).
2. C4 Prompt Firewall receives raw content, refuses bidi/zero-width code points as IDPI, rejects poison keys and substrings, recurses structures. Those code points are also stripped before substring matching so they cannot split a denylisted phrase; `\u00ad` (soft hyphen) is the one exception — normalised away rather than refused, because it occurs in real Catalog product text.
3. Clean envelope goes to C1 Protocol Abstraction.
4. C1 parses to InternalMandate (alias Mandate).
5. C3 Mandate Vault verifies signature and state (TTL, revocation, denylist).
6. C2 Semantic Catalog supplies price and max discount truth.
7. C5 Policy Engine evaluates Proposal against Mandate + Catalog + Guardrails.
8. On allow: execute test-mode Money action via Razorpay adapter.
9. C6 Audit Logger appends on every path with hash chain.
10. Response: `{ "allowed": bool, "reason_code": str | null, ... }`

C7 Chaos injects faults only at the Razorpay adapter. C8 exercises dark-pattern cases in tests.

See `ARCHITECTURE.md` for Mermaid diagrams of flow, components, boundaries, and data models.

### Components (C1–C8)

- **C1 Protocol Abstraction**: `parse_envelope(protocol, envelope) -> Mandate`. Structure only. Emits `ProtocolParseError.reason_code`.
- **C2 Semantic Catalog**: Agent-readable offers. SKU → price, max_discount. Static or simple store for MVP.
- **C3 Mandate Vault**: `Vault(db_path)`. `register_agent`, `store_mandate`, `verify_signature`, `validate_mandate`, `revoke_mandate`, `is_denied`, `add_to_denylist`. ES256 JWT. Failures via `VaultError.reason_code`.
- **C4 Prompt Firewall**: Deterministic IDPI sanitizer on raw input. No LLM.
- **C5 Policy Engine / Guardrails**: Deterministic bounds, SKU, price, discount, and dark-pattern checks. Returns `PolicyResult`.
- **C6 Audit Logger**: Append-only on SQLite or PostgreSQL. SHA-256 hash chain. Every allow and every Refusal writes here.
- **C7 Chaos**: Pre-dispatch timeout injection at the Razorpay adapter. Graceful Refusal + Audit.
- **C8 Dark-Pattern Tests**: Check false urgency, invented discounts and confirm-shaming in each Proposal.

## 4. Data Models

Amounts are non-negative integers in paise. Timestamps are timezone-aware UTC.

### Foundational: Mandate (InternalMandate)

```python
from datetime import datetime
from enum import Enum
from pydantic import BaseModel, Field

class Protocol(str, Enum):
    AP2 = "ap2"
    TAP = "tap"
    P3P = "p3p"
    UAP = "uap"

class OrderItem(BaseModel):
    sku: str
    quantity: int = Field(gt=0)
    unit_amount_paise: int = Field(ge=0)
    name: str | None = None

class Mandate(BaseModel):
    mandate_id: str
    agent_id: str
    user_id: str | None = None
    protocol: Protocol
    max_amount_paise: int = Field(ge=0)
    currency: str = "INR"
    sku_allowlist: list[str] = Field(min_length=1)
    expires_at: datetime
    items: list[OrderItem] = Field(default_factory=list)

InternalMandate = Mandate
```

Mandate is the single canonical spend authority object. Parser, Vault, Policy, Money action, and Audit operate on it.

### Other Core Models

- `Proposal`: mandate_id, merchant_id (Catalog lookup key; not a DB column), items, quoted_total_paise, quoted_discount_paise, copy (strings scanned by Guardrails).
- `CatalogItem`: sku, name, description, unit_amount_paise, inventory, discount_bounds (`min_percent`/`max_percent`), categories.
- `AgentIdentity`: agent_id, public_key_pem, created_at.
- `ValidationResult`: gate, allowed, reason_code.
- `PolicyResult`: mandate_id, allowed, reason_code, violations.
- `AuditEntry`: entry_id, timestamp, agent_id, mandate_id, action, outcome, metadata_json, previous_hash, entry_hash and optional request and response hashes.

All models are Pydantic v2. No untyped dicts stand in for Mandate.

## 5. HTTP contract

The service runs on port 8000. Open `/docs` for the request schemas. The [executable example](../src/demo.py) runs all checkout stages with fresh keys.

| Method | Path | Credentials | Purpose |
| --- | --- | --- | --- |
| GET | `/health` | Public | Liveness, returns `status: healthy` |
| GET | `/metrics` | Dedicated Bearer token | Optional Prometheus scrape. Disabled by default and omitted from OpenAPI |
| GET | `/v1/catalog`, `/v1/catalog/{sku}` | Merchant | Supply `merchant_id` as a query parameter |
| POST | `/v1/agents` | Merchant | Register `agent_id` and P-256 `public_key_pem` |
| POST | `/v1/agents/{agent_id}/denylist` | Merchant | Block the Agent |
| POST | `/v1/mandates/store` | Merchant | Persist approved Mandate bounds |
| POST | `/v1/mandates/validate`, `/v1/mandates/revoke` | Merchant | Submit an object containing `mandate_id` |
| GET | `/v1/mandates/{mandate_id}` | Merchant | Read bounds and subsequent payment state |
| POST | `/v1/mandates/{mandate_id}/reconcile` | Merchant | Recover a reserved test order by receipt and ID |
| POST | `/v1/checkout/propose` | Merchant | Evaluate a Proposal without submitting an order |
| POST | `/v1/envelopes`, `/v1/checkout/execute` | Merchant and Agent | Send `protocol`, `envelope` and `proposal` |
| GET | `/v1/audit/mandate/{mandate_id}` | Merchant | Read a Mandate's entries without global verification |
| GET | `/v1/audit?mandate_id=…` | Merchant | Verify the global chain and filter its entries |
| GET | `/v1/audit`, `/v1/audit/export` | Audit admin | Export verified full chain |
| POST | `/webhooks/razorpay` | Razorpay signature | Apply test payment events |
| POST | `/mcp/` | Merchant | Optional JSON-RPC Catalog tool when MCP is enabled |

### Request correlation

Each HTTP response except a metrics scrape carries a new `X-Request-ID`, the W3C trace ID in `X-Trace-ID` and seconds to response headers in `X-Process-Time`. A valid incoming `traceparent` can join an upstream trace. These IDs carry no authority. See [telemetry](OBSERVABILITY.md) for the data collected and the dedicated scrape credential.

### Signing and credentials

- Merchant requests carry `X-API-Key` set to `API_KEY`. For full export, supply `AUDIT_ADMIN_API_KEY` instead. Both keys are private to trusted services. Agent callers must go through the Merchant backend.
- Supply the Agent's compact ES256 JWT as `Authorization: Bearer <token>`. The header `kid` and subject `sub` both match the registered Agent ID. The integer `exp` is a Unix timestamp. The supplied signing helper caps the lifetime at five minutes or Mandate expiry, whichever comes first.
- The `mandate` claim is the complete canonical `Mandate.authority()` object without server-managed payment fields. The `proposal` claim includes normalized defaults and the wire alias `copy`. For a Python Agent use `sign_checkout(mandate, proposal, private_pem)` from [crypto.py](../src/utils/crypto.py). The private key stays with the Agent.
- Agent IDs start with an ASCII letter, digit, underscore or hyphen. Later characters may also include dots and colons. Each ID must fit in a single denylist URL segment.
- Mandate IDs double as receipts. Use 1–40 ASCII letters, digits, hyphens or underscores. Store an offset-aware expiry and integer paise. Registrations are idempotent. Use a new ID to change a key or spending limit.
- All four project Protocol mappings accept canonical fields and a limited set of aliases including `id`, `agent.id`, `maxAmount`, `skus` and `expiresAt`. Conflicting aliases are refused. This is a demonstration subset of the wire formats.
- The INR order total must equal the sum of Catalog line amounts less the quoted discount, meet the 100-paise minimum and stay within the approved ceiling.
- Razorpay signs the raw webhook body with the webhook secret. See [Orders](https://razorpay.com/docs/api/orders/create/) and [webhook verification](https://razorpay.com/docs/webhooks/validate-test/).

### Results

With `MCP_ENABLED=true`, Merchant-authenticated JSON-RPC requests to `/mcp/` support `initialize`, `tools/list` and `tools/call` for `list_catalog_items`. Replies echo the request ID and include exactly one of `result` or `error`. The Catalog tool takes a `merchant_id` and returns the same items as `GET /v1/catalog`.

Checkout returns `mandate_id`, `allowed`, `reason_code`, `violations` and `payment`. On success `payment.id` is the Razorpay **order** ID. The later webhook records the payment ID. Domain Refusals return HTTP 200 with `allowed: false`. Invalid Agent credentials return 401 and an audited `invalid_signature` result.

Invalid Merchant keys return 401, insufficient export privileges return 403, and invalid request schemas return 422. These are HTTP errors before checkout evaluation. Replacing approved bounds or exporting a failed audit chain returns 409.

When SQLite reports `SQLITE_BUSY`, `SQLITE_LOCKED` or `SQLITE_FULL` during a request, the Gateway returns HTTP 503 with `{"detail":"storage_unavailable"}`. The same response covers pool timeouts, invalidated connections and PostgreSQL lock timeouts, deadlocks, serialization failures and full disks. PostgreSQL lock waits are bounded at five seconds per lock. No SQL, bound parameters or retry interval are included. An order may already exist at the provider. After storage recovers, [reconcile the original Mandate](#order-reconciliation) before attempting checkout again. For a payment notification, redeliver the same signed event with the same event ID.

A valid payment event that arrives before the order ID is stored may return HTTP 503 with `order_pending`. Its event ID remains available for redelivery. A saved order ID, exact amount and currency are required to apply a payment. A duplicate committed event returns `already_processed`.

The payment amount must be a positive JSON integer in paise within the signed 64-bit range of both databases. A signed payment with a missing, fractional, floating-point or out-of-range amount returns `not_applied` with `order_mismatch`. If the decoder cannot read the JSON, including an integer beyond Python's digit limit, the Gateway returns `malformed_json` before claiming the event.

### Order reconciliation

`POST /v1/mandates/{mandate_id}/reconcile` accepts the Merchant key and an optional `expected_order_id` query parameter. It reads the existing reservation even if authorization has since expired or been withdrawn. It never submits another order, authorizes new spending, releases the reservation or records a payment.

| HTTP | Result | Operator action |
| --- | --- | --- |
| 200 | `status` is `reconciled` or `already_recorded`, with `mandate_id` and `order_id` | Check the signed payment event separately |
| 404 | `reservation_not_found` | Check the database and original Mandate ID |
| 409 | `confirmation_required` | For an older reservation, confirm the order in the test dashboard and include its ID as `expected_order_id` |
| 409 | `order_not_found`, `order_ambiguous`, `order_mismatch`, `reservation_changed` or `order_conflict` | Preserve the reservation and investigate. Absence from a search cannot prove a request was never dispatched |
| 502 / 503 | Malformed provider response or provider unavailable | Retry the reconciliation request later |

New requests include a random correlation value in `notes.acit_attempt`. [Receipt search](https://razorpay.com/docs/api/orders/fetch-all/) can include substring matches. The Gateway requires exactly one exact receipt, rejects a full page of 100, and [fetches the order by ID](https://razorpay.com/docs/api/orders/fetch-with-id/) to confirm the receipt, integer amount, INR and marker. A note alone cannot establish a match. Use one test account and globally unique Mandate IDs. Only the authenticated provider response is used for recovery.

## 6. Security

- All external input starts untrusted. C4 Firewall is the sanitization boundary.
- Agent identity: ES256 JWT. `kid` header equals `sub` claim equals registered `agent_id`. Public key from Vault only.
- Mandate bounds and state enforced in Vault (C3) and Policy (C5).
- Guardrails screen each Proposal for false urgency, invented discounts and confirm-shaming. The Merchant must explicitly revoke a Mandate or denylist the Agent to block future attempts. The Gateway does not track a User’s conversation.
- Audit is append-only. No UPDATE or DELETE on the chain.
- No LLM on Firewall, Vault, Guardrails, verification, Money action, or hashing.
- OWASP agentic risks addressed: Agent Identity (ASI01), Indirect Prompt Injection (ASI02), Over-privileged Mandates (ASI03), Catalog integrity (ASI05), Logging (ASI06).

## 7. Implementation

- Language and stack: Python 3.11+, FastAPI, Pydantic v2, SQLite or PostgreSQL via SQLAlchemy, PyJWT + cryptography (ES256), Razorpay SDK (test keys only).
- Dependency injection: `db_path` supplied to Vault and Audit. Razorpay client injected at the execution seam.
- Verification spans unit, integration and chaos tests. See the [run guide](../README.md#verify-changes).
- Development rules live in [AGENTS.md](AGENTS.md) and [RULES.md](RULES.md).

## 8. Acceptance Criteria

- `docker compose up` serves the Gateway.
- `pytest tests/unit tests/integration tests/chaos -q` is green.
- Poisoned Protocol envelope → Refusal with `idpi_detected` + Audit event.
- Over-limit, expired, SKU-not-allowed, or revoked Mandate → Refusal + Audit event.
- A valid bounded Proposal produces a test-mode order ID in the response and Audit. A verified payment event adds the payment ID to Audit.
- Audit chain verifies: each hash equals `sha256(prev_hash || payload_json)`. Genesis uses 64 zeros.
- No live Razorpay keys or real money paths exist.
- No LLM calls on any gate or execution path.

## 9. Scope

The [original phases](PHASES.md) and [project brief](PRD.md) record the Buildathon requirements. For the current runtime, see the [architecture](ARCHITECTURE.md), [glossary](CONTEXT.md) and [architecture decisions](adr/).
