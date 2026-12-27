"""Money-action execute: Firewall → parsed Mandate → Guardrails → Vault → Razorpay → Audit.

One public interface. The HTTP adapter stays thin. No LLM.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from src.models.mandate import Mandate
from src.models.proposal import CheckoutExecuteResult, Proposal
from src.services.audit import AuditLogger
from src.services.chaos import PreDispatchTimeout
from src.services.executor import PaymentExecutor
from src.services.firewall import PromptFirewall
from src.services.policy import PolicyEngine
from src.services.protocol_parser import ProtocolParseError, parse_envelope
from src.services.vault import Reservation, Vault, VaultError

RETRY_BACKOFF_SECONDS = 0.05


class _ExpiredBeforeDispatch(Exception):
    """The worker has not sent anything, so releasing the reservation is safe."""


def _dispatch(
    executor: PaymentExecutor,
    mandate: Mandate,
    proposal: Proposal,
    expiry: int,
    reservation: Reservation,
) -> dict[str, Any]:
    # Policy, the SQLite writer lock and the worker queue can each take time.
    now = time.time()
    if now >= expiry:
        raise _ExpiredBeforeDispatch("invalid_signature")
    if now >= mandate.expires_at.timestamp():
        raise _ExpiredBeforeDispatch("mandate_invalid")
    return executor.execute(mandate, proposal, attempt_id=reservation.attempt_id)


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
        mandate_id=proposal.mandate_id,
        allowed=False,
        reason_code=reason_code,
        violations=[reason_code],
        payment=None,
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
    expiry = claims.get("exp")
    if (
        not isinstance(expiry, int)
        or claims.get("mandate") != mandate.authority()
        or claims.get("proposal") != proposal.model_dump(mode="json", by_alias=True)
    ):
        return await _refuse(audit, proposal, "invalid_signature")

    result = await policy.evaluate_proposal(proposal)
    if not result.allowed:
        return await _refuse(
            audit, proposal, result.reason_code or "mandate_invalid", mandate.agent_id
        )

    try:
        reservation = await vault.reserve_order(mandate, proposal.quoted_total_paise)
    except VaultError as exc:
        return await _refuse(audit, proposal, exc.reason_code, mandate.agent_id)

    # A lost HTTP response is ambiguous. Never send a second Orders POST in
    # that case. Only the explicit pre-dispatch fault proves nothing was sent.
    retried = False
    try:
        try:
            payment = await asyncio.to_thread(
                _dispatch, executor, mandate, proposal, expiry, reservation
            )
        except PreDispatchTimeout:
            retried = True
            if retry_backoff_seconds > 0:
                await asyncio.sleep(retry_backoff_seconds)
            if not await vault.validate_mandate(mandate.mandate_id):
                await vault.release_unsent_order(mandate.mandate_id)
                return await _refuse(audit, proposal, "mandate_invalid", mandate.agent_id, True)
            payment = await asyncio.to_thread(
                _dispatch, executor, mandate, proposal, expiry, reservation
            )
        if (
            not isinstance(payment, dict)
            or not isinstance(payment.get("id"), str)
            or not payment["id"].startswith("order_")
            or not isinstance(payment.get("amount"), int)
            or payment.get("receipt", mandate.mandate_id) != mandate.mandate_id
            or payment.get("amount") != proposal.quoted_total_paise
            or payment.get("currency") != mandate.currency
        ):
            raise ValueError("Invalid Razorpay order response")
    except _ExpiredBeforeDispatch as exc:
        await vault.release_unsent_order(mandate.mandate_id)
        return await _refuse(audit, proposal, str(exc), mandate.agent_id, retried)
    except Exception as exc:
        if isinstance(exc, PreDispatchTimeout):
            await vault.release_unsent_order(mandate.mandate_id)
        return await _refuse(audit, proposal, "executor_failure", mandate.agent_id, retried)

    metadata = {
        "order_id": payment["id"],
        "amount_paise": proposal.quoted_total_paise,
        "currency": mandate.currency,
        "merchant_id": proposal.merchant_id,
        "retried": retried,
    }
    try:
        async with vault.bind_order(reservation, payment["id"]) as session:
            if session is not None:
                await audit.log_entry(
                    {
                        "action": "checkout.execute",
                        "outcome": "ok",
                        "mandate_id": proposal.mandate_id,
                        "agent_id": mandate.agent_id,
                        "metadata_json": json.dumps(metadata),
                    },
                    session=session,
                )
    except VaultError:
        return await _refuse(audit, proposal, "executor_failure", mandate.agent_id, retried)
    return CheckoutExecuteResult(
        mandate_id=proposal.mandate_id,
        allowed=True,
        reason_code=None,
        violations=[],
        payment=payment,
    )
