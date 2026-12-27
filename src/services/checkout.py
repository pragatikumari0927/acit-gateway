"""Money-action execute: Firewall → parsed Mandate → Guardrails → Vault → Razorpay → Audit.

One public interface. The HTTP adapter stays thin. No LLM.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from src.models.mandate import Mandate
from src.models.proposal import CheckoutExecuteResult, Proposal
from src.services.audit import AuditLogger
from src.services.executor import PaymentExecutor
from src.services.firewall import PromptFirewall
from src.services.policy import PolicyEngine
from src.services.protocol_parser import ProtocolParseError, parse_envelope
from src.services.vault import Vault, VaultError

RETRY_BACKOFF_SECONDS = 0.05


def _is_transient(exc: BaseException) -> bool:
    """True for faults worth one more attempt: timeouts, dropped connections, 5xx.

    Razorpay's SDK cannot be imported in this environment, so the HTTP shape is
    read off the exception rather than matched against its error classes.
    """
    if isinstance(exc, TimeoutError | ConnectionError):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 500 <= status < 600


class _RetriedExecutorError(Exception):
    """Marks a fault that survived the one permitted retry."""


async def _execute_once_with_retry(
    executor: PaymentExecutor,
    mandate: Mandate,
    proposal: Proposal,
    backoff_seconds: float,
) -> tuple[dict[str, Any], bool]:
    """Run the Money action, retrying a transient fault exactly once.

    Returns the payment and whether a retry was needed. A first attempt that
    reaches Razorpay but loses its response leaves an order behind that the
    retry cannot see, so every retried attempt is recorded in Audit for
    reconciliation.
    """
    try:
        return await asyncio.to_thread(executor.execute, mandate, proposal), False
    except Exception as exc:
        if not _is_transient(exc):
            raise
        if backoff_seconds > 0:
            await asyncio.sleep(backoff_seconds)
        try:
            return await asyncio.to_thread(executor.execute, mandate, proposal), True
        except Exception as retry_exc:
            raise _RetriedExecutorError(str(retry_exc)) from retry_exc


async def _refuse(
    audit: AuditLogger,
    proposal: Proposal,
    reason_code: str,
    agent_id: str | None = None,
    retried: bool = False,
) -> CheckoutExecuteResult:
    metadata: dict[str, Any] = {"reason_code": reason_code}
    if retried:
        metadata["retried"] = True
    await audit.log_entry(
        {
            "action": "checkout.execute",
            "outcome": "refusal",
            "agent_id": agent_id,
            "mandate_id": proposal.mandate_id,
            "metadata_json": json.dumps(metadata),
        }
    )
    return CheckoutExecuteResult(
        mandate_id=proposal.mandate_id, allowed=False, reason_code=reason_code,
        violations=[reason_code], payment=None,
    )


async def run_execute(
    proposal: Proposal,
    *,
    token: str | None,
    protocol: str | None,
    envelope: dict[str, Any] | None,
    firewall: PromptFirewall,
    vault: Vault,
    policy: PolicyEngine,
    executor: PaymentExecutor,
    audit: AuditLogger,
    retry_backoff_seconds: float = RETRY_BACKOFF_SECONDS,
) -> CheckoutExecuteResult:
    """Gate a Money action. Fail closed: any Refusal writes Audit and skips Razorpay."""
    if envelope is None:
        return await _refuse(audit, proposal, "missing_envelope")
    ok, cleaned, reason = firewall.sanitize(envelope)
    if not ok or cleaned is None:
        return await _refuse(audit, proposal, reason or "idpi_detected")
    if not protocol:
        return await _refuse(audit, proposal, "unknown_protocol")
    try:
        parsed = parse_envelope(protocol, cleaned)
    except ProtocolParseError as exc:
        return await _refuse(audit, proposal, exc.reason_code)

    mandate = await vault.get_mandate(proposal.mandate_id)
    if mandate is None or parsed.authority() != mandate.authority():
        return await _refuse(audit, proposal, "mandate_invalid")

    try:
        claims = await vault.verify_signature(token or "", mandate.agent_id)
    except VaultError:
        return await _refuse(audit, proposal, "invalid_signature")
    if (
        not isinstance(claims.get("exp"), int)
        or claims.get("mandate") != mandate.authority()
        or claims.get("proposal") != proposal.model_dump(mode="json", by_alias=True)
    ):
        return await _refuse(audit, proposal, "invalid_signature")

    result = await policy.evaluate_proposal(proposal)
    if not result.allowed:
        return await _refuse(audit, proposal, result.reason_code or "mandate_invalid", mandate.agent_id)

    try:
        payment, retried = await _execute_once_with_retry(
            executor, mandate, proposal, retry_backoff_seconds
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed: any executor fault is a Refusal, never a 500
        return await _refuse(
            audit,
            proposal,
            "executor_failure",
            agent_id=mandate.agent_id,
            retried=isinstance(exc, _RetriedExecutorError),
        )

    await audit.log_entry(
        {
            "action": "checkout.execute",
            "outcome": "ok",
            "mandate_id": proposal.mandate_id,
            "agent_id": mandate.agent_id,
            "metadata_json": json.dumps({"retried": True}) if retried else None,
        }
    )
    return CheckoutExecuteResult(
        mandate_id=proposal.mandate_id,
        allowed=True,
        reason_code=None,
        violations=[],
        payment=payment,
    )
