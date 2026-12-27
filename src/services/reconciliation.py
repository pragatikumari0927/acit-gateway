"""Recover saved reservations through read-only Razorpay calls."""

from __future__ import annotations

import asyncio
import json
from typing import Literal

from pydantic import BaseModel

from src.services.audit import AuditLogger
from src.services.executor import LookupFailure, PaymentExecutor
from src.services.vault import Vault, VaultError


class ReconciliationResult(BaseModel):
    mandate_id: str
    status: Literal["reconciled", "already_recorded"]
    order_id: str


class OrderReconciler:
    """Share identical recovery work for one application lifespan on its event loop."""

    def __init__(self) -> None:
        self._pending: dict[tuple[Vault, str, str | None], asyncio.Task[ReconciliationResult]] = {}

    async def reconcile(
        self,
        mandate_id: str,
        expected_order_id: str | None,
        vault: Vault,
        executor: PaymentExecutor,
        audit: AuditLogger,
    ) -> ReconciliationResult:
        """Join before reading SQLite and publish only after the binding and Audit commit."""
        key = (vault, mandate_id, expected_order_id)
        # No await between checking and registering. Never reuse a completed lookup.
        task = self._pending.get(key)
        if task is not None and not task.done():
            result = await asyncio.shield(task)
            return result.model_copy(update={"status": "already_recorded"})

        def finished(done: asyncio.Task[ReconciliationResult]) -> None:
            if self._pending.get(key) is done:
                del self._pending[key]
            if not done.cancelled():
                done.exception()  # Observe failures even if every HTTP caller disconnected.

        task = asyncio.create_task(
            reconcile_order(mandate_id, expected_order_id, vault, executor, audit)
        )
        self._pending[key] = task
        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def drain(self) -> None:
        """Finish any remaining recoveries before disposing the database engine."""
        await asyncio.gather(*self._pending.values(), return_exceptions=True)


async def reconcile_order(
    mandate_id: str,
    expected_order_id: str | None,
    vault: Vault,
    executor: PaymentExecutor,
    audit: AuditLogger,
) -> ReconciliationResult:
    """Recover the exact saved attempt. Never submit, release or mark it paid."""
    reservation = await vault.get_reservation(mandate_id)
    if reservation is None:
        raise LookupFailure("reservation_not_found")
    if reservation.order_id is not None:
        if expected_order_id is not None and expected_order_id != reservation.order_id:
            raise LookupFailure("order_conflict")
        return ReconciliationResult(
            mandate_id=mandate_id, status="already_recorded", order_id=reservation.order_id
        )

    # Old builds used the receipt alone. Require independent operator confirmation.
    if reservation.attempt_id is None and expected_order_id is None:
        raise LookupFailure("confirmation_required")
    mandate = await vault.get_mandate(mandate_id)
    if not mandate or mandate.currency != "INR":
        raise LookupFailure("mandate_invalid")
    try:
        try:
            provider_id = await asyncio.to_thread(
                executor.find_order, mandate_id, reservation.amount_paise, reservation.attempt_id
            )
        except LookupFailure:
            raise
        except Exception:
            # SDK errors can include provider diagnostics. Keep them out of HTTP and Audit.
            raise LookupFailure("provider_unavailable") from None
        if expected_order_id is not None and expected_order_id != provider_id:
            raise LookupFailure("order_mismatch")
        async with vault.bind_order(reservation, provider_id) as session:
            if session is None:
                return ReconciliationResult(
                    mandate_id=mandate_id, status="already_recorded", order_id=provider_id
                )
            await audit.log_entry(
                {
                    "action": "checkout.reconcile",
                    "outcome": "ok",
                    "agent_id": mandate.agent_id,
                    "mandate_id": mandate_id,
                    "metadata_json": json.dumps(
                        {
                            "order_id": provider_id,
                            "amount_paise": reservation.amount_paise,
                            "currency": mandate.currency,
                            "legacy": reservation.attempt_id is None,
                        }
                    ),
                },
                session=session,
            )
    except (LookupFailure, VaultError) as exc:
        reason = exc.reason_code if isinstance(exc, VaultError) else str(exc)
        await audit.log_entry(
            {
                "action": "checkout.reconcile",
                "outcome": "refusal",
                "agent_id": mandate.agent_id,
                "mandate_id": mandate_id,
                "metadata_json": json.dumps({"reason_code": reason}),
            }
        )
        raise LookupFailure(reason) from None
    return ReconciliationResult(mandate_id=mandate_id, status="reconciled", order_id=provider_id)
