"""Mandate Vault (C3): identity, storage, TTL/revocation/denylist.

SQLModel + aiosqlite-backed. db_path injected. Public methods per spec — all async.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from secrets import token_hex
from pathlib import Path
from typing import Any

from sqlalchemy import delete
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import make_engine
from src.db.models import AgentRow, CheckoutAttemptRow, CheckoutRow, DenylistRow, MandateRow
from src.models.mandate import Mandate
from src.utils.crypto import verify_jwt


@dataclass(frozen=True)
class Reservation:
    mandate_id: str
    amount_paise: int
    attempt_id: str | None
    order_id: str | None = None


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
            await session.exec(
                insert(AgentRow)
                .values(
                    agent_id=agent_id,
                    public_key_pem=public_key_pem,
                    created_at=datetime.now(UTC).isoformat(),
                )
                .on_conflict_do_nothing()
            )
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
            await session.exec(
                insert(MandateRow)
                .values(
                    mandate_id=mandate.mandate_id,
                    agent_id=mandate.agent_id,
                    payload=mandate.model_dump_json(),
                    expires_at=mandate.expires_at.isoformat(),
                    revoked=0,
                )
                .on_conflict_do_nothing()
            )
            row = await session.get(MandateRow, mandate.mandate_id)
            if row is None or row.revoked:
                raise VaultError("mandate_revoked")
            if Mandate.model_validate_json(row.payload).authority() != mandate.authority():
                raise VaultError("mandate_conflict")
            await session.commit()

    async def reserve_order(self, mandate: Mandate, amount_paise: int) -> Reservation:
        """Claim a single order and recheck authorization in the same transaction."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            result = await session.exec(
                insert(CheckoutRow)
                .values(
                    mandate_id=mandate.mandate_id,
                    amount_paise=amount_paise,
                )
                .on_conflict_do_nothing()
            )
            if not result.rowcount:
                raise VaultError("order_already_requested")
            row = await session.get(MandateRow, mandate.mandate_id)
            if (
                row is None
                or row.revoked
                or datetime.now(UTC) >= mandate.expires_at
                or await session.get(DenylistRow, mandate.agent_id) is not None
                or Mandate.model_validate_json(row.payload).payment_status == "captured"
            ):
                raise VaultError("mandate_invalid")
            attempt_id = token_hex(16)
            session.add(CheckoutAttemptRow(mandate_id=mandate.mandate_id, attempt_id=attempt_id))
            await session.commit()
            return Reservation(mandate.mandate_id, amount_paise, attempt_id)

    async def release_unsent_order(self, mandate_id: str) -> None:
        """Release a reservation only after a confirmed pre-dispatch failure."""
        async with AsyncSession(self.engine) as session:
            await session.exec(
                delete(CheckoutRow).where(
                    col(CheckoutRow.mandate_id) == mandate_id,
                    col(CheckoutRow.order_id).is_(None),
                )
            )
            await session.commit()

    async def get_reservation(self, mandate_id: str) -> Reservation | None:
        """Read one snapshot before any network call. Older reservations lack a marker."""
        await self._ensure_schema_once()
        async with AsyncSession(self.engine) as session:
            stmt = (
                select(CheckoutRow, CheckoutAttemptRow)
                .outerjoin(CheckoutAttemptRow)
                .where(CheckoutRow.mandate_id == mandate_id)
            )
            result = (await session.exec(stmt)).first()
            if result is None:
                return None
            row, attempt = result
            return Reservation(
                mandate_id, row.amount_paise, attempt.attempt_id if attempt else None, row.order_id
            )

    @asynccontextmanager
    async def bind_order(
        self, expected: Reservation, order_id: str
    ) -> AsyncIterator[AsyncSession | None]:
        """Atomically attach the provider ID and let the caller append Audit.

        A repeat of the same binding yields None. A different binding or a
        replaced reservation fails closed, including after a slow network read.
        """
        async with AsyncSession(self.engine) as session, session.begin():
            conn = await session.connection()
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            row = await session.get(CheckoutRow, expected.mandate_id)
            attempt = await session.get(CheckoutAttemptRow, expected.mandate_id)
            if (
                row is None
                or row.amount_paise != expected.amount_paise
                or (attempt.attempt_id if attempt else None) != expected.attempt_id
            ):
                raise VaultError("reservation_changed")
            if row.order_id == order_id:
                yield None
                return
            if row.order_id is not None:
                raise VaultError("order_conflict")
            row.order_id = order_id
            try:
                await session.flush()
            except IntegrityError as exc:
                raise VaultError("order_conflict") from exc
            yield session

    async def record_order(self, mandate_id: str, order_id: str) -> None:
        """Import a known mapping for existing callers that seed test data."""
        reservation = await self.get_reservation(mandate_id)
        if not reservation or reservation.order_id is not None:
            raise VaultError("order_not_pending")
        async with self.bind_order(reservation, order_id):
            pass

    async def apply_payment_update(
        self,
        session: AsyncSession,
        order_id: str,
        amount: int,
        currency: str,
        payment_status: str,
        payment_id: str,
    ) -> Mandate:
        """Apply a payment inside the SQLite transaction that claimed its event."""
        stmt = select(CheckoutRow).where(CheckoutRow.order_id == order_id)
        order = (await session.exec(stmt)).first()
        if order is None:
            # A notification can beat bind_order(). An amount match is only
            # a reason to request redelivery, never authority to apply payment.
            if isinstance(amount, int) and currency == "INR":
                pending = (
                    select(CheckoutRow.mandate_id)
                    .where(
                        col(CheckoutRow.order_id).is_(None),
                        CheckoutRow.amount_paise == amount,
                    )
                    .limit(1)
                )
                if (await session.exec(pending)).first() is not None:
                    raise VaultError("order_pending")
            raise VaultError("mandate_not_found")
        if amount != order.amount_paise or currency != "INR":
            raise VaultError("order_mismatch")
        row = await session.get(MandateRow, order.mandate_id)
        if row is None:
            raise VaultError("mandate_not_found")
        mandate = Mandate.model_validate_json(row.payload)
        if mandate.payment_status == "captured":
            raise VaultError("already_captured")
        mandate.payment_status = payment_status
        mandate.last_payment_id = payment_id
        row.payload = mandate.model_dump_json()
        return mandate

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
            await session.exec(
                insert(DenylistRow).values(agent_id=agent_id, added_at=now).on_conflict_do_nothing()
            )
            await session.commit()
