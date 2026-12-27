"""Protocol parser for C1: turns raw Protocol envelopes into Mandate.

Public seam: parse_envelope(protocol, envelope) -> Mandate
Per-protocol: parse_ap2, parse_tap, parse_p3p, parse_uap (structure only).

Failures raise ProtocolParseError with .reason_code (string).
"""

from __future__ import annotations

from pydantic import ValidationError

from src.models.mandate import Mandate, Protocol


class ProtocolParseError(Exception):
    """Raised when a Protocol envelope cannot be parsed to Mandate."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = reason_code
        super().__init__(message or reason_code)


def parse_envelope(protocol: str | Protocol, envelope: dict) -> Mandate:
    """Dispatch to the appropriate parser by protocol.

    protocol may be enum or string name.
    """
    if isinstance(protocol, str):
        try:
            proto = Protocol(protocol.lower())
        except ValueError:
            raise ProtocolParseError("unknown_protocol") from None
    else:
        proto = protocol

    if not isinstance(envelope, dict):
        raise ProtocolParseError("invalid_envelope")

    if proto == Protocol.AP2:
        return parse_ap2(envelope)
    if proto == Protocol.TAP:
        return parse_tap(envelope)
    if proto == Protocol.P3P:
        return parse_p3p(envelope)
    if proto == Protocol.UAP:
        return parse_uap(envelope)

    raise ProtocolParseError("unknown_protocol")


def parse_ap2(envelope: dict) -> Mandate:
    """AP2 envelope -> Mandate (structure only for Phase 1)."""
    # Minimal normalization for TDD; later phases can enrich.
    return _normalize_to_mandate(envelope, Protocol.AP2)


def parse_tap(envelope: dict) -> Mandate:
    return _normalize_to_mandate(envelope, Protocol.TAP)


def parse_p3p(envelope: dict) -> Mandate:
    return _normalize_to_mandate(envelope, Protocol.P3P)


def parse_uap(envelope: dict) -> Mandate:
    return _normalize_to_mandate(envelope, Protocol.UAP)


def _normalize_to_mandate(envelope: dict, protocol: Protocol) -> Mandate:
    """Map the supported wire aliases, then validate all bounds together."""
    data = envelope.copy()
    for parent, field in (("mandate", "mandate_id"), ("agent", "agent_id")):
        if parent in data:
            nested = data[parent]
            if not isinstance(nested, dict) or field in data:
                raise ProtocolParseError("invalid_envelope")
            data[field] = nested.get("id")
    for alias, field in (
        ("id", "mandate_id"),
        ("maxAmount", "max_amount_paise"),
        ("skus", "sku_allowlist"),
        ("expiresAt", "expires_at"),
    ):
        if alias in data:
            if field in data:
                raise ProtocolParseError("invalid_envelope")
            data[field] = data.pop(alias)

    if not data.get("mandate_id") or not data.get("agent_id"):
        raise ProtocolParseError("missing_required_field")
    if data.get("expires_at") is None:
        raise ProtocolParseError("missing_expires_at")
    if data.get("protocol", protocol) != protocol:
        raise ProtocolParseError("invalid_envelope")
    if data.get("payment_status") is not None or data.get("last_payment_id") is not None:
        raise ProtocolParseError("invalid_envelope")
    try:
        return Mandate.model_validate({**data, "protocol": protocol})
    except ValidationError as exc:
        raise ProtocolParseError("invalid_envelope") from exc
