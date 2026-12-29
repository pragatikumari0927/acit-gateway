"""Audit Logger (C7): SHA-256 hash-chained append-only event log.

Deterministic. No LLM. Each entry's `entry_hash = sha256(previous_hash + canonical_fields)`.
Genesis entry uses `previous_hash = "0" * 64`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import BigInteger, literal_column
from sqlalchemy.orm import Session
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import SchemaInitializer, make_engine, run_write
from src.db.models import AuditRow

GENESIS_HASH = "0" * 64
# The chain follows the insertion sequence, even for tied timestamps or a clock rollback.
_APPEND_ORDER = literal_column("rowid", BigInteger)


def _canonical_fields(entry: dict[str, Any]) -> str:
    """Stable canonical form of audit-relevant fields for hashing."""
    payload = {
        "entry_id": entry["entry_id"],
        "timestamp": entry["timestamp"],
        "agent_id": entry.get("agent_id"),
        "mandate_id": entry.get("mandate_id"),
        "action": entry["action"],
        "outcome": entry["outcome"],
        "request_hash": entry.get("request_hash"),
        "response_hash": entry.get("response_hash"),
        "metadata_json": entry.get("metadata_json"),
        "previous_hash": entry["previous_hash"],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _compute_entry_hash(entry: dict[str, Any]) -> str:
    return hashlib.sha256(
        (entry["previous_hash"] + _canonical_fields(entry)).encode("utf-8")
    ).hexdigest()


def verify_audit_rows(rows: Iterable[AuditRow]) -> bool:
    """Verify an ordered snapshot without opening or initializing the database."""
    expected_prev = GENESIS_HASH
    for row in rows:
        if row.previous_hash != expected_prev:
            return False
        if _compute_entry_hash(row.model_dump()) != row.entry_hash:
            return False
        expected_prev = row.entry_hash
    return True


class AuditLogger:
    """Append-only SHA-256 hash-chained audit log."""

    def __init__(self, db_path: str | Path, *, engine: AsyncEngine | None = None) -> None:
        self.db_path = str(db_path)
        self.engine = engine or make_engine(self.db_path)
        self._schema = SchemaInitializer(self.engine)

    def _last_entry_hash(self, session: Session) -> str:
        stmt = select(AuditRow.entry_hash).order_by(_APPEND_ORDER.desc()).limit(1)
        entry_hash = session.scalar(stmt)
        return GENESIS_HASH if entry_hash is None else entry_hash

    async def log_entry(
        self,
        entry: dict[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> str:
        """Append in the caller's session or reserve a standalone writer."""
        if session is not None:
            return await session.run_sync(self.append_to, entry)
        await self._schema.ensure()

        def standalone(writer: Session) -> str:
            if self.engine.dialect.name == "sqlite":
                writer.connection().exec_driver_sql("BEGIN IMMEDIATE")
            return self.append_to(writer, entry)

        return await run_write(self.engine, standalone)

    def append_to(self, session: Session, entry: dict[str, Any]) -> str:
        """Append with the caller's session, holding the chain tail until commit."""
        entry_id = entry.get("entry_id") or str(uuid.uuid4())
        timestamp = entry.get("timestamp") or datetime.now(UTC).isoformat()
        if self.engine.dialect.name == "postgresql":
            # This also covers an empty chain. A separate statement after
            # waiting sees the prior writer's commit at READ COMMITTED.
            session.connection().exec_driver_sql("SELECT pg_advisory_xact_lock(17491001)")
        previous_hash = self._last_entry_hash(session)
        record = {
            "entry_id": entry_id,
            "timestamp": timestamp,
            "agent_id": entry.get("agent_id"),
            "mandate_id": entry.get("mandate_id"),
            "action": entry["action"],
            "outcome": entry["outcome"],
            "request_hash": entry.get("request_hash"),
            "response_hash": entry.get("response_hash"),
            "metadata_json": entry.get("metadata_json"),
            "previous_hash": previous_hash,
        }
        record["entry_hash"] = _compute_entry_hash(record)
        session.add(AuditRow(**record))
        return entry_id

    async def verify_chain(self, rows: list[AuditRow] | None = None) -> bool:
        """Verify exactly the snapshot returned to an exporter, or fetch one."""
        if rows is None:
            rows = await self.get_full_chain()
        return verify_audit_rows(rows)

    async def get_full_chain(self) -> list[AuditRow]:
        """Return the complete Audit chain, oldest first."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            stmt = select(AuditRow).order_by(_APPEND_ORDER)
            return list((await session.exec(stmt)).all())

    async def get_chain(self, mandate_id: str) -> list[AuditRow]:
        """Return Audit rows for one Mandate, oldest first.

        Does not verify the global chain; use verify_chain() for that.
        """
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            stmt = select(AuditRow).where(AuditRow.mandate_id == mandate_id).order_by(_APPEND_ORDER)
            return list((await session.exec(stmt)).all())
