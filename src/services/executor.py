"""PaymentExecutor: Razorpay test-mode adapter for Money actions.

Never constructs a live-key client. ChaosInjector, if provided, runs immediately
before the matching Razorpay SDK call. Capture is off by default.
"""

from __future__ import annotations

import re
from typing import Any

from src.config import settings
from src.models.mandate import Mandate
from src.models.proposal import Proposal
from src.services.chaos import ChaosInjector


class LookupFailure(Exception):
    """A public, credential-free reason for leaving the reservation in place."""


def _check_match(
    item: Any,
    receipt: str,
    amount: int,
    attempt_id: str | None,
) -> str:
    if not isinstance(item, dict):
        raise LookupFailure("invalid_provider_response")
    provider_id = item.get("id")
    notes = item.get("notes")
    marker = notes.get("acit_attempt") if isinstance(notes, dict) else None
    if (
        not isinstance(provider_id, str)
        or not re.fullmatch(r"order_[A-Za-z0-9_-]{1,80}", provider_id)
        or item.get("entity") != "order"
        or item.get("receipt") != receipt
        or not isinstance(item.get("amount"), int)
        or isinstance(item["amount"], bool)
        or item["amount"] != amount
        or item.get("currency") != "INR"
        or marker != attempt_id
    ):
        raise LookupFailure("order_mismatch")
    return provider_id


class PaymentExecutor:
    """Thin wrapper around razorpay.Client. TEST MODE only."""

    def __init__(
        self,
        client: Any | None = None,
        chaos: ChaosInjector | None = None,
        capture: bool = False,
    ) -> None:
        key_id = settings.RAZORPAY_KEY_ID
        if not str(key_id).startswith("rzp_test_"):
            raise RuntimeError("Razorpay TEST MODE only")
        if client is None:
            import razorpay  # type: ignore[import-untyped]

            client = razorpay.Client(auth=(key_id, settings.RAZORPAY_KEY_SECRET))
        self._client = client
        self._chaos = chaos
        self._capture = capture

    def create_order(
        self,
        amount: int,
        currency: str = "INR",
        receipt: str | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a Razorpay order (amount in paise)."""
        if self._chaos is not None:
            self._chaos.inject_failure("razorpay_create_order")
        payload: dict[str, Any] = {"amount": amount, "currency": currency}
        if receipt is not None:
            payload["receipt"] = receipt
        if attempt_id:
            payload["notes"] = {"acit_attempt": attempt_id}
        result: dict[str, Any] = self._client.order.create(payload, timeout=(3, 10))
        if attempt_id and receipt:
            _check_match(result, receipt, amount, attempt_id)
        return result

    def find_order(self, receipt: str, amount: int, attempt_id: str | None) -> str:
        """Return only the verified ID to the reconciliation path."""
        result = self.fetch_verified_order(receipt, amount, attempt_id)
        provider_id: str = result["id"]
        return provider_id

    def fetch_verified_order(
        self, receipt: str, amount: int, attempt_id: str | None
    ) -> dict[str, Any]:
        """Read only. Receipt search can include partial matches and truncated pages."""
        page = self._client.order.all({"receipt": receipt, "count": 100}, timeout=(3, 10))
        items = page.get("items") if isinstance(page, dict) else None
        if (
            not isinstance(items, list)
            or page.get("entity") != "collection"
            or not isinstance(page.get("count"), int)
            or isinstance(page["count"], bool)
            or page["count"] != len(items)
            or any(not isinstance(i, dict) for i in items)
        ):
            raise LookupFailure("invalid_provider_response")
        matches = [item for item in items if item.get("receipt") == receipt]
        if len(items) >= 100 or len(matches) > 1:
            raise LookupFailure("order_ambiguous")
        if not matches:
            raise LookupFailure("order_not_found")
        provider_id = _check_match(matches[0], receipt, amount, attempt_id)
        fetched: dict[str, Any] = self._client.order.fetch(provider_id, timeout=(3, 10))
        if _check_match(fetched, receipt, amount, attempt_id) != provider_id:
            raise LookupFailure("order_mismatch")
        return fetched

    def capture_payment(self, payment_id: str, amount: int) -> dict[str, Any]:
        """Capture a Razorpay payment (amount in paise)."""
        if self._chaos is not None:
            self._chaos.inject_failure("razorpay_capture_payment")
        result: dict[str, Any] = self._client.payment.capture(payment_id, amount, timeout=(3, 10))
        return result

    def execute(
        self,
        mandate: Mandate,
        proposal: Proposal,
        payment_id: str | None = None,
        *,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        """Create an order for the Proposal. Capture only if enabled."""
        created = self.create_order(
            amount=proposal.quoted_total_paise,
            currency=mandate.currency,
            receipt=mandate.mandate_id,
            attempt_id=attempt_id,
        )
        if self._capture and payment_id:
            captured = self.capture_payment(payment_id, proposal.quoted_total_paise)
            return {"order": created, "capture": captured}
        return created
