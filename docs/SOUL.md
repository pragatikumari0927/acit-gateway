# ACIT Gateway principles

A User delegates bounded authority to a software Agent. The Merchant records that authority and presents the Agent’s signed Proposal to the Gateway. The Gateway must be able to explain every checkout decision.

1. **Keep authorization deterministic.** The [Money path](adr/0002-no-llm-on-money-path.md) uses the Firewall, parser, Vault and Guardrails. A signature alone cannot authorize a cart that exceeds the Mandate.
2. **Keep test mode mandatory.** Settings require a Razorpay test key. The Merchant keeps the service credential, the Agent keeps its signing key, and full Audit export uses a separate credential.
3. **Make decisions visible.** [Checkout](../src/services/checkout.py) records approvals and coded Refusals. HTTP authentication and schema errors can occur before checkout. Poisoned input is refused under the [invisible character decision](adr/0004-refuse-invisible-characters.md).
4. **Protect against duplicate orders.** A SQLite reservation survives restarts. Only confirmed pre-dispatch faults may be retried automatically. An uncertain response requires reconciliation against the provider receipt.
5. **Separate orders from payments.** A signed event must match the saved order ID, amount and currency. The [event claim](../src/services/idempotency.py), payment state and Audit append commit together in SQLite. A captured payment cannot regress to failed.
6. **State the limits of evidence.** The [local chain](adr/0003-sqlite-hash-chain-audit.md) detects inconsistencies in the retained entries. It cannot establish that no one deleted the tail or replaced the whole database.

Money-path safety comes first, followed by Audit integrity and developer convenience. Reproduce bugs with a failing test before changing these behaviors. See [working instructions](AGENTS.md) and [private reporting](../SECURITY.md).

> Structure adapted from [affaan-m/ECC](https://github.com/affaan-m/ECC)'s SOUL.md (MIT).
