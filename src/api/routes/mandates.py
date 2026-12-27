"""Mandate Vault routes."""

from __future__ import annotations

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.dependencies import require_merchant, get_vault
from src.models.mandate import Mandate
from src.services.vault import Vault, VaultError

router = APIRouter(dependencies=[Depends(require_merchant)])


class AgentRegistration(BaseModel):
    # Each registered ID must be addressable by the denylist route.
    agent_id: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]*$")
    public_key_pem: str = Field(min_length=1, max_length=4096)


@router.post("/agents")
async def register_agent(
    body: AgentRegistration,
    vault: Vault = Depends(get_vault),
) -> dict[str, str]:
    """Enroll a P-256 public key from the trusted Merchant."""
    try:
        key = serialization.load_pem_public_key(body.public_key_pem.encode())
    except (ValueError, UnsupportedAlgorithm):
        raise HTTPException(status_code=422, detail="invalid_public_key") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise HTTPException(status_code=422, detail="invalid_public_key")
    pem = key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    try:
        await vault.register_agent(body.agent_id, pem)
    except VaultError as exc:
        raise HTTPException(status_code=409, detail=exc.reason_code) from exc
    return {"agent_id": body.agent_id}


class MandateIdBody(BaseModel):
    mandate_id: str


@router.post("/mandates/validate")
async def validate_mandate(
    body: MandateIdBody,
    vault: Vault = Depends(get_vault),
) -> dict[str, bool | str]:
    """Check whether a Mandate is currently valid (TTL, revocation, denylist)."""
    valid = await vault.validate_mandate(body.mandate_id)
    return {"mandate_id": body.mandate_id, "valid": valid}


@router.post("/mandates/store")
async def store_mandate(
    mandate: Mandate,
    vault: Vault = Depends(get_vault),
) -> dict[str, str]:
    """Persist a Mandate. Revoked ids cannot be overwritten."""
    if not await vault.has_agent(mandate.agent_id):
        raise HTTPException(status_code=400, detail="unknown_agent")
    try:
        await vault.store_mandate(mandate)
    except VaultError as exc:
        code = 409 if exc.reason_code == "mandate_conflict" else 400
        raise HTTPException(status_code=code, detail=exc.reason_code) from exc
    return {"mandate_id": mandate.mandate_id}


@router.post("/mandates/revoke")
async def revoke_mandate(
    body: MandateIdBody,
    vault: Vault = Depends(get_vault),
) -> dict[str, str]:
    """Withdraw authorization permanently for this Mandate."""
    if await vault.get_mandate(body.mandate_id) is None:
        raise HTTPException(status_code=404, detail="mandate_not_found")
    await vault.revoke_mandate(body.mandate_id)
    return {"mandate_id": body.mandate_id}


@router.get("/mandates/{mandate_id}")
async def read_mandate(
    mandate_id: str,
    vault: Vault = Depends(get_vault),
) -> Mandate:
    """Return a stored Mandate payload."""
    mandate = await vault.get_mandate(mandate_id)
    if mandate is None:
        raise HTTPException(status_code=404, detail="mandate_not_found")
    return mandate


@router.post("/agents/{agent_id}/denylist")
async def deny_agent(agent_id: str, vault: Vault = Depends(get_vault)) -> dict[str, str]:
    """Block further Mandate use by a registered Agent."""
    if not await vault.has_agent(agent_id):
        raise HTTPException(status_code=404, detail="unknown_agent")
    await vault.add_to_denylist(agent_id)
    return {"agent_id": agent_id}
