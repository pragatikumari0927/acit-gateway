"""Mandate Vault (C3): identity, storage, TTL/revocation/denylist.

Async services share a database session when committing related effects.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from secrets import token_hex
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, delete, text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.core import SchemaInitializer, insert_for, make_engine, run_write, write_session
from src.db.models import AgentRow, CheckoutAttemptRow, CheckoutRow, DenylistRow, MandateRow
from src.models.mandate import Mandate
from src.services.audit import AuditLogger
from src.utils.crypto import verify_jwt

_MAX_INTEGER = (1 << 63) - 1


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
    """Persistent store for agents + mandates + denylist. db_path injected."""

    def __init__(self, db_path: str | Path, *, engine: AsyncEngine | None = None) -> None:
        self.db_path = str(db_path)
        self.engine = engine or make_engine(self.db_path)
        self._schema = SchemaInitializer(self.engine)

    async def register_agent(self, agent_id: str, public_key_pem: str) -> None:
        """Register once. A retry must never replace a different public key."""
        await self._schema.ensure()
        async with write_session(self.engine) as session:
            await session.exec(
                insert_for(session, AgentRow)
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

    async def has_agent(self, agent_id: str) -> bool:
        """Check registration before accepting a Merchant's Mandate."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            return await session.get(AgentRow, agent_id) is not None

    async def store_mandate(self, mandate: Mandate) -> None:
        """Store immutable authority. Payment state belongs to the webhook only."""
        if mandate.payment_status is not None or mandate.last_payment_id is not None:
            raise VaultError("invalid_payment_state")
        await self._schema.ensure()
        async with write_session(self.engine) as session:
            await session.exec(
                insert_for(session, MandateRow)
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

    async def reserve_order(self, mandate: Mandate, amount_paise: int) -> Reservation:
        """Claim a single order and recheck authorization in the same transaction."""
        await self._schema.ensure()

        def reserve(session: Session) -> Reservation:
            result = session.connection().execute(
                insert_for(session, CheckoutRow)
                .values(
                    mandate_id=mandate.mandate_id,
                    amount_paise=amount_paise,
                )
                .on_conflict_do_nothing()
            )
            if not result.rowcount:
                raise VaultError("order_already_requested")
            # A missing denylist row cannot be locked. Serialize against denial
            # on a stable Agent key before taking a fresh READ COMMITTED snapshot.
            postgres = self.engine.dialect.name == "postgresql"
            if postgres:
                session.execute(
                    text("SELECT pg_advisory_xact_lock_shared(17491003, hashtext(:agent))"),
                    {"agent": mandate.agent_id},
                )
            current = self._active_mandate(session, mandate.mandate_id, lock=postgres)
            if (
                current is None
                or current.authority() != mandate.authority()
                or current.payment_status == "captured"
            ):
                raise VaultError("mandate_invalid")
            attempt_id = token_hex(16)
            session.add(CheckoutAttemptRow(mandate_id=mandate.mandate_id, attempt_id=attempt_id))
            return Reservation(mandate.mandate_id, amount_paise, attempt_id)

        return await run_write(self.engine, reserve)

    async def release_unsent_order(self, mandate_id: str) -> None:
        """Release a reservation only after a confirmed pre-dispatch failure."""
        async with write_session(self.engine) as session:
            await session.exec(
                delete(CheckoutRow).where(
                    col(CheckoutRow.mandate_id) == mandate_id,
                    col(CheckoutRow.order_id).is_(None),
                )
            )

    async def get_reservation(self, mandate_id: str) -> Reservation | None:
        """Read one snapshot before any network call. Older reservations lack a marker."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            return await session.run_sync(self._reservation, mandate_id)

    def _reservation(self, session: Session, mandate_id: str) -> Reservation | None:
        stmt = (
            select(CheckoutRow, CheckoutAttemptRow)
            .outerjoin(CheckoutAttemptRow)
            .where(CheckoutRow.mandate_id == mandate_id)
        )
        result = session.execute(stmt).first()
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
        async with write_session(self.engine) as session:
            bound = await session.run_sync(self._bind, expected, order_id)
            yield session if bound else None

    async def bind_and_audit(
        self, expected: Reservation, order_id: str, audit: AuditLogger, entry: dict[str, Any]
    ) -> bool:
        """Commit the provider ID and Audit together, including during recovery."""

        def record(session: Session) -> bool:
            if not self._bind(session, expected, order_id):
                return False
            audit.append_to(session, entry)
            return True

        return await run_write(self.engine, record)

    def _bind(self, session: Session, expected: Reservation, order_id: str) -> bool:
        # The UPDATE itself serializes competing bindings. A NULL marker
        # matches only a legacy reservation without an attempt row.
        marker = (
            select(CheckoutAttemptRow.attempt_id)
            .where(CheckoutAttemptRow.mandate_id == expected.mandate_id)
            .scalar_subquery()
        )
        bind = (
            update(CheckoutRow)
            .where(
                col(CheckoutRow.mandate_id) == expected.mandate_id,
                col(CheckoutRow.amount_paise) == expected.amount_paise,
                col(CheckoutRow.order_id).is_(None),
                marker == expected.attempt_id,
            )
            .values(order_id=order_id)
        )
        conn = session.connection()
        try:
            result = conn.execute(bind)
        except IntegrityError as exc:
            raise VaultError("order_conflict") from exc
        if result.rowcount == 1:
            return True

        # Diagnose only a failed match, under the same transaction.
        current = self._reservation(session, expected.mandate_id)
        if (
            current is None
            or current.amount_paise != expected.amount_paise
            or current.attempt_id != expected.attempt_id
        ):
            raise VaultError("reservation_changed")
        if current.order_id != order_id:
            raise VaultError("order_conflict")
        return False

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
        amount: object,
        currency: str,
        payment_status: str,
        payment_id: str,
    ) -> Mandate:
        """Support callers that already hold an async event claim."""
        return await session.run_sync(
            self.apply_payment_in, order_id, amount, currency, payment_status, payment_id
        )

    def apply_payment_in(
        self,
        session: Session,
        order_id: str,
        amount: object,
        currency: str,
        payment_status: str,
        payment_id: str,
    ) -> Mandate:
        """Apply a payment with the session that claimed its event."""
        # JSON floats and booleans can equal integers. Both stores bind signed 64-bit values.
        if (
            not isinstance(amount, int)
            or isinstance(amount, bool)
            or not 0 < amount <= _MAX_INTEGER
        ):
            raise VaultError("order_mismatch")
        postgres = self.engine.dialect.name == "postgresql"
        stmt = (
            select(CheckoutRow.amount_paise, MandateRow)
            .join(
                MandateRow,
                col(CheckoutRow.mandate_id) == MandateRow.mandate_id,
                isouter=not postgres,
            )
            .where(CheckoutRow.order_id == order_id)
        )
        if postgres:
            # Distinct event IDs may target the same Mandate. Reread under
            # its row lock before deciding whether capture is terminal.
            stmt = stmt.with_for_update(of=MandateRow)
        order = session.execute(stmt).first()
        if order is None:
            # A notification can beat bind_order(). An amount match is only
            # a reason to request redelivery, never authority to apply payment.
            if currency == "INR":
                unbound: ColumnElement[bool] = col(CheckoutRow.order_id).is_(None)
                if postgres:
                    # A binding may have committed since the first statement.
                    unbound = unbound | (col(CheckoutRow.order_id) == order_id)
                pending = (
                    select(CheckoutRow.mandate_id)
                    .where(unbound, CheckoutRow.amount_paise == amount)
                    .limit(1)
                )
                if session.scalar(pending) is not None:
                    raise VaultError("order_pending")
            raise VaultError("mandate_not_found")
        saved_amount, row = order
        if amount != saved_amount or currency != "INR":
            raise VaultError("order_mismatch")
        if row is None:
            raise VaultError("mandate_not_found")
        mandate = Mandate.model_validate_json(row.payload)
        if mandate.payment_status == "captured":
            raise VaultError("already_captured")
        mandate.payment_status = payment_status
        mandate.last_payment_id = payment_id
        row.payload = mandate.model_dump_json()
        return mandate

    async def authenticate_checkout(
        self, mandate_id: str, parsed: Mandate, token: str
    ) -> tuple[Mandate, dict[str, Any]]:
        """Read the immutable Mandate and registered signing key in one snapshot."""
        await self._schema.ensure()
        stmt = (
            select(MandateRow.payload, AgentRow.public_key_pem)
            .outerjoin(AgentRow, col(MandateRow.agent_id) == AgentRow.agent_id)
            .where(MandateRow.mandate_id == mandate_id, MandateRow.agent_id == parsed.agent_id)
        )
        async with AsyncSession(self.engine) as session:
            row = (await session.exec(stmt)).first()
        if row is None:
            raise VaultError("mandate_invalid")
        mandate = Mandate.model_validate_json(row[0])
        if parsed.authority() != mandate.authority():
            raise VaultError("mandate_invalid")
        if not row[1]:
            raise VaultError("invalid_signature")
        return mandate, self._verify(token, mandate.agent_id, row[1])

    async def verify_signature(self, token: str, agent_id: str) -> dict[str, Any]:
        """Verify an Agent token independently of a checkout."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            row = await session.get(AgentRow, agent_id)
        if not row:
            raise VaultError("unknown_agent")
        return self._verify(token, agent_id, row.public_key_pem)

    @staticmethod
    def _verify(token: str, agent_id: str, pub: str) -> dict[str, Any]:
        try:
            claims = verify_jwt(token, pub)
        except Exception as e:  # jwt errors
            raise VaultError("invalid_signature") from e
        if claims.get("sub") != agent_id:
            raise VaultError("invalid_signature")
        return claims

    async def get_mandate(self, mandate_id: str) -> Mandate | None:
        """Return the stored Mandate payload, or None if missing."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            row = await session.get(MandateRow, mandate_id)
        if row is None:
            return None
        return Mandate.model_validate_json(row.payload)

    async def validate_mandate(self, mandate_id: str) -> bool:
        """Check current spending authority."""
        return await self.get_active_mandate(mandate_id) is not None

    async def get_active_mandate(self, mandate_id: str) -> Mandate | None:
        """Read policy bounds and current eligibility together."""
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            return await session.run_sync(self._active_mandate, mandate_id)

    def _active_mandate(
        self, session: Session, mandate_id: str, *, lock: bool = False
    ) -> Mandate | None:
        stmt = (
            select(MandateRow.payload, MandateRow.expires_at)
            .outerjoin(DenylistRow, col(MandateRow.agent_id) == DenylistRow.agent_id)
            .where(
                MandateRow.mandate_id == mandate_id,
                MandateRow.revoked == 0,
                col(DenylistRow.agent_id).is_(None),
            )
        )
        if lock:
            stmt = stmt.with_for_update(read=True, of=MandateRow)
        row = session.execute(stmt).first()
        if row is None:
            return None
        try:
            expiry = datetime.fromisoformat(row[1])
        except (ValueError, TypeError):
            return None
        if expiry.tzinfo is None or datetime.now(UTC) >= expiry:
            return None
        return Mandate.model_validate_json(row[0])

    async def revoke_mandate(self, mandate_id: str) -> None:
        await self._schema.ensure()
        async with write_session(self.engine) as session:
            row = await session.get(MandateRow, mandate_id)
            if row:
                row.revoked = 1
                session.add(row)

    async def is_denied(self, agent_id: str) -> bool:
        await self._schema.ensure()
        async with AsyncSession(self.engine) as session:
            row = await session.get(DenylistRow, agent_id)
        return row is not None

    async def add_to_denylist(self, agent_id: str) -> None:
        await self._schema.ensure()
        now = datetime.now(UTC).isoformat()
        async with write_session(self.engine) as session:
            if self.engine.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(17491003, hashtext(:agent))"),
                    {"agent": agent_id},
                )
            await session.exec(
                insert_for(session, DenylistRow)
                .values(agent_id=agent_id, added_at=now)
                .on_conflict_do_nothing()
            )
