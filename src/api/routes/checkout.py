"""Checkout propose (policy only) and execute (gated Money action)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from src.api.dependencies import (
    get_audit,
    get_executor,
    get_firewall,
    get_policy,
    get_vault,
    require_merchant,
)
from src.models.proposal import CheckoutExecuteResult, PolicyResult, Proposal
from src.observability import Operation, operation
from src.services.audit import AuditLogger
from src.services.checkout import run_execute
from src.services.executor import LookupFailure, PaymentExecutor
from src.services.reconciliation import OrderReconciler, ReconciliationResult
from src.services.firewall import PromptFirewall
from src.services.policy import PolicyEngine
from src.services.vault import Vault

router = APIRouter(dependencies=[Depends(require_merchant)])


class CheckoutExecuteRequest(BaseModel):
    proposal: Proposal
    protocol: str | None = None
    envelope: dict[str, Any] | None = None


@router.post("/checkout/propose", response_model=PolicyResult)
async def propose(
    proposal: Proposal,
    policy: PolicyEngine = Depends(get_policy),
    audit: AuditLogger = Depends(get_audit),
) -> PolicyResult:
    """Evaluate Guardrails only. No Money action."""
    result = await policy.evaluate_proposal(proposal)
    await audit.log_entry(
        {
            "action": "checkout.propose",
            "outcome": "ok" if result.allowed else "refusal",
            "mandate_id": proposal.mandate_id,
            "metadata_json": json.dumps({"reason_code": result.reason_code}),
        }
    )
    return result


@router.post("/envelopes", response_model=CheckoutExecuteResult)
@router.post("/checkout/execute", response_model=CheckoutExecuteResult)
async def execute_checkout(
    request: Request,
    body: CheckoutExecuteRequest,
    response: Response,
    bearer: HTTPAuthorizationCredentials | None = Security(HTTPBearer(auto_error=False)),
    firewall: PromptFirewall = Depends(get_firewall),
    vault: Vault = Depends(get_vault),
    policy: PolicyEngine = Depends(get_policy),
    executor: PaymentExecutor = Depends(get_executor),
    audit: AuditLogger = Depends(get_audit),
) -> CheckoutExecuteResult:
    """HTTP adapter for run_execute. Fail closed: Refusal never calls Razorpay."""
    with operation(request, Operation.CHECKOUT) as finish:
        result = await run_execute(
            body.proposal,
            token=bearer.credentials if bearer else None,
            protocol=body.protocol,
            envelope=body.envelope,
            firewall=firewall,
            vault=vault,
            policy=policy,
            executor=executor,
            audit=audit,
        )
        finish("allowed" if result.allowed else result.reason_code or "other")
    if result.reason_code == "invalid_signature":
        response.status_code = 401
        response.headers["WWW-Authenticate"] = "Bearer"
    return result


@router.post("/mandates/{mandate_id}/reconcile")
async def reconcile(
    request: Request,
    mandate_id: str,
    expected_order_id: str | None = None,
    vault: Vault = Depends(get_vault),
    executor: PaymentExecutor = Depends(get_executor),
    audit: AuditLogger = Depends(get_audit),
) -> ReconciliationResult:
    """Recover a missing Razorpay order ID. Legacy reservations require expected_order_id."""
    reconciler: OrderReconciler = request.app.state.reconciler
    with operation(request, Operation.RECONCILE) as finish:
        try:
            result = await reconciler.reconcile(
                mandate_id, expected_order_id, vault, executor, audit
            )
            finish(result.status)
            return result
        except LookupFailure as exc:
            finish("failed")
            reason = str(exc)
            code = {
                "reservation_not_found": 404,
                "invalid_provider_response": 502,
                "provider_unavailable": 503,
            }.get(reason, 409)
            raise HTTPException(status_code=code, detail=reason) from None
