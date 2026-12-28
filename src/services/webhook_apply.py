"""Reconcile a verified Razorpay payment against the Gateway's saved order."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from src.services.audit import AuditLogger
from src.services.idempotency import IdempotencyStore
from src.services.vault import Vault, VaultError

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
    store: IdempotencyStore,
    vault: Vault,
    audit: AuditLogger,
    payload: dict[str, Any],
    event_id: str,
) -> dict[str, str]:
    """Only update the Mandate whose recorded order matches the payment."""

    def apply(session: Session) -> dict[str, str]:
        event = payload.get("event")
        if not isinstance(event, str) or event not in _STATUSES:
            return {"status": "not_applied", "reason": "unknown_event"}

        entity = _payment_entity(payload)
        order_id = entity.get("order_id")
        payment_id = entity.get("id")
        if not isinstance(order_id, str) or not order_id:
            return {"status": "not_applied", "reason": "mandate_not_found"}
        if not isinstance(payment_id, str) or not payment_id:
            return {"status": "not_applied", "reason": "order_mismatch"}
        status = _STATUSES[event]
        try:
            mandate = vault.apply_payment_in(
                session,
                order_id,
                entity.get("amount", 0),
                entity.get("currency", ""),
                status,
                payment_id,
            )
        except VaultError as exc:
            if exc.reason_code == "order_pending":
                session.rollback()
                return {"status": "retry", "reason": exc.reason_code}
            return {"status": "not_applied", "reason": exc.reason_code}

        audit.append_to(
            session,
            {
                "action": "webhook.apply",
                "outcome": status,
                "mandate_id": mandate.mandate_id,
                "agent_id": mandate.agent_id,
                "metadata_json": json.dumps(
                    {
                        "event_id": event_id,
                        "event_type": event,
                        "order_id": order_id,
                        "payment_id": payment_id,
                    },
                    separators=(",", ":"),
                ),
            },
        )
        return {"status": "applied"}

    result = await store.apply_once(event_id, apply)
    return result if result is not None else {"status": "already_processed"}
