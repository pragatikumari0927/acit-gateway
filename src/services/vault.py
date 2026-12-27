"""Mandate Vault (C3): identity, storage, TTL/revocation/denylist.

SQLModel + aiosqlite-backed. db_path injected. Public methods per spec — all async.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import col, select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import make_engine
from src.db.models import AgentRow, CheckoutRow, DenylistRow, MandateRow
from src.models.mandate import Mandate
from src.utils.crypto import verify_jwt


class VaultError(Exception):
    """Vault domain failure with reason_code."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = reason_code
        super().__init__(message or reason_code)


class Vault:
    """SQLite-backed store for agents + mandates + denylist. db_path injected."""

    def __init__(self, db_path: str | Path, *, engine: AsyncEngine | None = None) -> None:
        self.db_path = str(db_path)
        self.engine = engine or make_engine(self.db_path)
        self._schema_initialized = False

    async def _ensure_schema_once(self) -> None:
        """Create tables if they don't exist (called once)."""
        if self._schema_initialized:
            return
        from sqlmodel import SQLModel

        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        self._schema_initialized = True

    async def register_agent(self, agent_id: str, public_key_pem: str) -> None:
        """Register once. A retry must never replace a different public key."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            await session.exec(insert(AgentRow).values(
                agent_id=agent_id, public_key_pem=public_key_pem,
                created_at=datetime.now(UTC).isoformat(),
            ).on_conflict_do_nothing())
            agent = await session.get(AgentRow, agent_id)
            if agent is None or agent.public_key_pem != public_key_pem:
                raise VaultError("agent_key_conflict")
            await session.commit()

    async def has_agent(self, agent_id: str) -> bool:
        """Check registration before accepting a Merchant's Mandate."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            return await session.get(AgentRow, agent_id) is not None

    async def store_mandate(self, mandate: Mandate) -> None:
        """Store immutable authority. Payment state belongs to the webhook only."""
        if mandate.payment_status is not None or mandate.last_payment_id is not None:
            raise VaultError("invalid_payment_state")
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            await session.exec(insert(MandateRow).values(
                mandate_id=mandate.mandate_id, agent_id=mandate.agent_id,
                payload=mandate.model_dump_json(), expires_at=mandate.expires_at.isoformat(),
                revoked=0,
            ).on_conflict_do_nothing())
            row = await session.get(MandateRow, mandate.mandate_id)
            if row is None or row.revoked:
                raise VaultError("mandate_revoked")
            if Mandate.model_validate_json(row.payload).authority() != mandate.authority():
                raise VaultError("mandate_conflict")
            await session.commit()

    async def reserve_order(self, mandate: Mandate, amount_paise: int) -> None:
        """Claim a single order and recheck authorization in the same transaction."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            result = await session.exec(insert(CheckoutRow).values(
                mandate_id=mandate.mandate_id, amount_paise=amount_paise,
            ).on_conflict_do_nothing())
            if not result.rowcount:
                raise VaultError("order_already_requested")
            row = await session.get(MandateRow, mandate.mandate_id)
            if (
                row is None or row.revoked or datetime.now(UTC) >= mandate.expires_at
                or await session.get(DenylistRow, mandate.agent_id) is not None
                or Mandate.model_validate_json(row.payload).payment_status == "captured"
            ):
                raise VaultError("mandate_invalid")
            await session.commit()

    async def record_order(self, mandate_id: str, order_id: str) -> None:
        """Remember the provider-generated order ID for payment webhooks."""
        async with AsyncSession(self.engine) as session:
            row = await session.get(CheckoutRow, mandate_id)
            if not row or row.order_id is not None:
                raise VaultError("order_not_pending")
            row.order_id = order_id
            await session.commit()

    async def get_order(self, order_id: str) -> CheckoutRow | None:
        """Find the checkout corresponding to this Razorpay order."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            stmt = select(CheckoutRow).where(CheckoutRow.order_id == order_id)
            return (await session.exec(stmt)).first()

    async def apply_payment_update(
        self,
        mandate_id: str,
        payment_status: str,
        last_payment_id: str | None,
    ) -> str:
        """Write only payment_status and last_payment_id on the stored payload.

        Never moves a captured payment back to failed. Other stored mandate
        fields are kept as they currently are in the database.
        Returns "applied", "already_captured", or "missing".
        """
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            conn = await session.connection()
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            row = await session.get(MandateRow, mandate_id)
            if row is None:
                return "missing"
            mandate = Mandate.model_validate_json(row.payload)
            if mandate.payment_status == "captured":
                return "already_captured"
            mandate.payment_status = payment_status
            if last_payment_id is not None:
                mandate.last_payment_id = last_payment_id
            row.payload = mandate.model_dump_json()
            session.add(row)
            await session.commit()
        return "applied"

    async def verify_signature(self, token: str, agent_id: str) -> dict[str, Any]:
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(AgentRow, agent_id)
        if not row:
            raise VaultError("unknown_agent")
        pub = row.public_key_pem
        try:
            claims = verify_jwt(token, pub)
        except Exception as e:  # jwt errors
            raise VaultError("invalid_signature") from e
        if claims.get("sub") != agent_id:
            raise VaultError("invalid_signature")
        return claims

    async def get_mandate(self, mandate_id: str) -> Mandate | None:
        """Return the stored Mandate payload, or None if missing."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(MandateRow, mandate_id)
        if row is None:
            return None
        return Mandate.model_validate_json(row.payload)

    async def validate_mandate(self, mandate_id: str) -> bool:
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            stmt = (
                select(
                    MandateRow.expires_at,
                    MandateRow.revoked,
                    col(DenylistRow.agent_id).is_not(None).label("denied"),
                )
                .where(MandateRow.mandate_id == mandate_id)
                .outerjoin(DenylistRow, col(MandateRow.agent_id) == DenylistRow.agent_id)
            )
            row = (await session.exec(stmt)).first()
        if not row:
            return False
        expires_at, revoked, denied = row
        if revoked or denied:
            return False
        try:
            exp = datetime.fromisoformat(expires_at)
        except Exception:  # noqa: BLE001 - tolerate bad stored data
            return False
        return exp.tzinfo is not None and datetime.now(UTC) < exp

    async def revoke_mandate(self, mandate_id: str) -> None:
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(MandateRow, mandate_id)
            if row:
                row.revoked = 1
                session.add(row)
                await session.commit()

    async def is_denied(self, agent_id: str) -> bool:
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            row = await session.get(DenylistRow, agent_id)
        return row is not None

    async def add_to_denylist(self, agent_id: str) -> None:
        await self._ensure_schema_once()
        now = datetime.now(UTC).isoformat()
        async with AsyncSession(self.engine) as session:
            existing = await session.get(DenylistRow, agent_id)
            if existing:
                existing.added_at = now
            else:
                session.add(DenylistRow(agent_id=agent_id, added_at=now))
            await session.commit()
