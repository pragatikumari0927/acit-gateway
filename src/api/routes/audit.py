"""Audit read routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from src.api.dependencies import get_audit, require_audit_admin, require_audit_reader, require_merchant
from src.db.models import AuditRow
from src.models.audit import AuditEntry
from src.services.audit import AuditLogger

router = APIRouter()


def _to_audit_entry(row: AuditRow) -> AuditEntry:
    return AuditEntry(
        entry_id=row.entry_id,
        timestamp=row.timestamp,
        agent_id=row.agent_id,
        mandate_id=row.mandate_id,
        action=row.action,
        outcome=row.outcome,
        request_hash=row.request_hash,
        response_hash=row.response_hash,
        metadata_json=row.metadata_json,
        previous_hash=row.previous_hash,
        entry_hash=row.entry_hash,
    )


@router.get("/audit/mandate/{mandate_id}", dependencies=[Depends(require_merchant)])
async def audit_for_mandate(
    mandate_id: str,
    audit: AuditLogger = Depends(get_audit),
) -> dict[str, list[AuditEntry] | str]:
    """Return the Audit chain slice for one Mandate, oldest first."""
    rows = await audit.get_chain(mandate_id)
    entries = [_to_audit_entry(row) for row in rows]
    return {"mandate_id": mandate_id, "entries": entries}


@router.get("/audit/export", dependencies=[Depends(require_audit_admin)])
async def audit_export(
    audit: AuditLogger = Depends(get_audit),
) -> dict[str, bool | list[AuditEntry]]:
    """Return the verified full Audit chain to an audit-admin operator."""
    return await _verified_entries(audit)


@router.get("/audit", dependencies=[Depends(require_audit_reader)])
async def query_audit(
    mandate_id: str | None = None,
    audit: AuditLogger = Depends(get_audit),
) -> dict[str, bool | list[AuditEntry]]:
    """Verify the complete chain before filtering to the requested Mandate."""
    return await _verified_entries(audit, mandate_id)


async def _verified_entries(
    audit: AuditLogger, mandate_id: str | None = None,
) -> dict[str, bool | list[AuditEntry]]:
    rows = await audit.get_full_chain()
    if not await audit.verify_chain(rows):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Audit chain verification failed",
        )
    entries = [_to_audit_entry(row) for row in rows
               if mandate_id is None or row.mandate_id == mandate_id]
    return {"chain_ok": True, "entries": entries}
