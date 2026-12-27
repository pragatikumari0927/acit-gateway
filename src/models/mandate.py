"""Mandate model (InternalMandate) and supporting types for C1 Protocol Abstraction.

Amounts in paise (int). Timestamps are timezone-aware UTC.
All validation via Pydantic v2.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field


class Protocol(str, Enum):
    AP2 = "ap2"
    TAP = "tap"
    P3P = "p3p"
    UAP = "uap"


class OrderItem(BaseModel):
    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0, strict=True)
    unit_amount_paise: int = Field(ge=0, strict=True)
    name: str | None = None


class Mandate(BaseModel):
    mandate_id: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    agent_id: str = Field(min_length=1)
    user_id: str | None = None
    protocol: Protocol
    max_amount_paise: int = Field(ge=0, strict=True)
    currency: str = "INR"
    sku_allowlist: list[str] = Field(min_length=1)
    expires_at: AwareDatetime
    items: list[OrderItem] = Field(default_factory=list)
    payment_status: str | None = None
    last_payment_id: str | None = None

    def authority(self) -> dict[str, Any]:
        """Canonical signed bounds, independent of subsequent payment updates."""
        return self.model_dump(mode="json", exclude={"payment_status", "last_payment_id"})


InternalMandate = Mandate
