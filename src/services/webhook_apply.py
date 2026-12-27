"""Reconcile a verified Razorpay payment against the Gateway's saved order."""

from __future__ import annotations

import json
from typing import Any

from src.services.audit import AuditLogger
from src.services.vault import Vault

_STATUSES = {"payment.captured": "captured", "payment.failed": "failed"}


def _payment_entity(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload
    for name in ("payload", "payment", "entity"):
        child = value.get(name)
        if not isinstance(child, dict):
            return {}
        value = child
    return value


def event_idempotency_key(payload: dict[str, Any]) -> str:
    """Fallback for deliveries without the Razorpay event ID header."""
    event = payload.get("event")
    entity = _payment_entity(payload)
    payment_id = entity.get("id") or entity.get("order_id")
    if payment_id:
        return f"{event}:{payment_id}"
    return f"{event}_{payload.get('created_at', '')}"


async def apply_verified_event(
    *,
    vault: Vault,
    audit: AuditLogger,
    payload: dict[str, Any],
    event_id: str,
) -> dict[str, str]:
    """Only update the Mandate whose recorded order matches the payment."""
    event = payload.get("event")
    if not isinstance(event, str) or event not in _STATUSES:
        return {"status": "not_applied", "reason": "unknown_event"}

    entity = _payment_entity(payload)
    order_id = entity.get("order_id")
    order = await vault.get_order(order_id) if isinstance(order_id, str) else None
    if not order:
        return {"status": "not_applied", "reason": "mandate_not_found"}

    payment_id = entity.get("id")
    if (
        not isinstance(payment_id, str) or not payment_id
        or entity.get("amount") != order.amount_paise
        or entity.get("currency") != "INR"
    ):
        return {"status": "not_applied", "reason": "order_mismatch"}

    mandate = await vault.get_mandate(order.mandate_id)
    if mandate is None:
        return {"status": "not_applied", "reason": "mandate_not_found"}
    status = _STATUSES[event]
    outcome = await vault.apply_payment_update(mandate.mandate_id, status, payment_id)
    if outcome != "applied":
        return {"status": "not_applied", "reason": outcome}

    await audit.log_entry({
        "action": "webhook.apply",
        "outcome": status,
        "mandate_id": mandate.mandate_id,
        "agent_id": mandate.agent_id,
        "metadata_json": json.dumps({
            "event_id": event_id,
            "event_type": event,
            "order_id": order_id,
            "payment_id": payment_id,
        }, separators=(",", ":")),
    })
    return {"status": "applied"}
