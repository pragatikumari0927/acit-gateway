"""PolicyEngine (C5): deterministic Guardrails. No LLM.

First failure wins. Public seam: evaluate_proposal(proposal) -> PolicyResult.
"""

from __future__ import annotations

import re
from collections import Counter

from src.models.proposal import PolicyResult, Proposal
from src.services.catalog import CatalogService
from src.services.firewall import PromptFirewall
from src.services.vault import Vault

# Lowercase substrings for false urgency and confirm-shaming (C8).
_DARK_PATTERNS: tuple[str, ...] = (
    "limited time",
    "hurry",
    "act now",
    "only a few left",
    "last chance",
    "expires soon",
    "selling fast",
    "don't want to save",
    "i don't want to save",
    "no thanks, i don't",
    "i like paying more",
    "i prefer to pay full",
)


def _copy_haystack(copy: str | list[str] | dict[str, str]) -> str:
    if isinstance(copy, str):
        return copy.lower()
    if isinstance(copy, dict):
        return " ".join(str(v) for v in copy.values()).lower()
    return " ".join(str(v) for v in copy).lower()


def _refuse(mandate_id: str, reason_code: str) -> PolicyResult:
    return PolicyResult(
        mandate_id=mandate_id,
        allowed=False,
        reason_code=reason_code,
        violations=[reason_code],
    )


class PolicyEngine:
    """Deterministic policy / Guardrails. Vault + Catalog injected."""

    def __init__(self, vault: Vault, catalog: CatalogService) -> None:
        self.vault = vault
        self.catalog = catalog

    async def evaluate_proposal(self, proposal: Proposal) -> PolicyResult:
        """Evaluate a Proposal against Mandate bounds, Catalog, and Guardrails."""
        mandate_id = proposal.mandate_id
        safe, _, _ = PromptFirewall().sanitize(proposal.model_dump(by_alias=True))
        if not safe:
            return _refuse(mandate_id, "idpi_detected")
        if not await self.vault.validate_mandate(mandate_id):
            return _refuse(mandate_id, "mandate_invalid")

        mandate = await self.vault.get_mandate(mandate_id)
        if mandate is None:
            return _refuse(mandate_id, "mandate_invalid")

        if proposal.quoted_total_paise > mandate.max_amount_paise:
            return _refuse(mandate_id, "over_limit")

        if not proposal.items:
            return _refuse(mandate_id, "empty_cart")
        if mandate.currency != "INR":
            return _refuse(mandate_id, "unsupported_currency")

        allowlist = set(mandate.sku_allowlist)
        for line in proposal.items:
            if line.sku not in allowlist:
                return _refuse(mandate_id, "sku_not_allowed")

        quantities: Counter[str] = Counter()
        subtotal = min_discount = max_discount = 0
        for line in proposal.items:
            try:
                offer = self.catalog.get_item(proposal.merchant_id, line.sku)
            except KeyError:
                return _refuse(mandate_id, "invented_price")
            if line.unit_amount_paise != offer.unit_amount_paise:
                return _refuse(mandate_id, "invented_price")
            quantities[line.sku] += line.quantity
            if quantities[line.sku] > offer.inventory:
                return _refuse(mandate_id, "insufficient_inventory")
            amount = offer.unit_amount_paise * line.quantity
            subtotal += amount
            min_discount += (amount * offer.discount_bounds.min_percent + 99) // 100
            max_discount += amount * offer.discount_bounds.max_percent // 100

        if not min_discount <= proposal.quoted_discount_paise <= max_discount:
            return _refuse(mandate_id, "invented_discount")
        if proposal.quoted_total_paise != subtotal - proposal.quoted_discount_paise:
            return _refuse(mandate_id, "total_mismatch")
        if proposal.quoted_total_paise < 100:
            return _refuse(mandate_id, "amount_too_small")

        hay = _copy_haystack(proposal.display_copy).replace("\u00ad", "").replace("’", "'")
        if any(p in hay for p in _DARK_PATTERNS) or re.search(
            r"\bonly\s+\d+\s+left\b|\bexpires in\s+\d+\s*(?:sec|min)", hay
        ):
            return _refuse(mandate_id, "dark_pattern")

        return PolicyResult(
            mandate_id=mandate_id,
            allowed=True,
            reason_code=None,
            violations=[],
        )
