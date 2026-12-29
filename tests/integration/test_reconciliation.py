"""Recover a lost response through the HTTP API and the installed Razorpay SDK."""

from __future__ import annotations

import asyncio
import hmac
import json
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from requests import Session

from src.api import dependencies as deps
from src.config import settings
from src.main import app
from src.models import Mandate, Proposal
from src.utils.crypto import generate_es256_keypair, sign_checkout

pytestmark = pytest.mark.asyncio
PATH = "/v1/mandates/m-recovery/reconcile"


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'recovery.db'}")
    deps.get_engine.cache_clear()
    deps.get_vault.cache_clear()
    deps.get_audit.cache_clear()
    deps.get_idempotency.cache_clear()
    private, public = generate_es256_keypair()
    mandate = Mandate(
        mandate_id="m-recovery",
        agent_id="a-recovery",
        protocol="ap2",
        max_amount_paise=20000,
        sku_allowlist=["SKU-001"],
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    proposal = Proposal(
        mandate_id=mandate.mandate_id,
        merchant_id="m_test",
        quoted_total_paise=19900,
        items=[{"sku": "SKU-001", "quantity": 1, "unit_amount_paise": 19900}],
    )
    body = {
        "protocol": "ap2",
        "envelope": mandate.authority(),
        "proposal": proposal.model_dump(mode="json", by_alias=True),
    }
    remote = {"items": [], "calls": []}

    def send(session, request, **kwargs):
        url = urlsplit(request.url)
        assert url.netloc == "api.razorpay.com"
        assert kwargs["timeout"] == (3, 10)
        remote["calls"].append((request.method, url.path))
        if request.method == "POST":
            data = json.loads(request.body)
            remote["items"].append(
                {
                    **data,
                    "id": "order_recovered",
                    "entity": "order",
                    "status": "created",
                }
            )
            if "reply" in remote:
                return httpx.Response(200, json=remote["items"][0] | remote["reply"])
            raise TimeoutError("provider accepted the POST but its reply was lost")
        assert request.method == "GET"
        if gate := remote.get("gate"):
            loop, entered, release = gate
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=10)
        if remote.get("fault"):
            raise TimeoutError("do not leak provider details")
        if url.path == "/v1/orders":
            assert parse_qs(url.query)["receipt"] == ["m-recovery"]
            items = remote["items"]
            return httpx.Response(
                200,
                json=remote.get(
                    "page",
                    {
                        "entity": "collection",
                        "count": len(items),
                        "items": items,
                    },
                ),
            )
        assert url.path == "/v1/orders/order_recovered"
        return httpx.Response(200, json=remote.get("by_id", remote["items"][0]))

    monkeypatch.setattr(Session, "send", send)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            app=app,
            base_url="http://test",
            headers={"X-API-Key": settings.API_KEY},
        ) as client,
    ):
        reg = {"agent_id": mandate.agent_id, "public_key_pem": public}
        (await client.post("/v1/agents", json=reg)).raise_for_status()
        (await client.post("/v1/mandates/store", json=mandate.authority())).raise_for_status()

        async def submit():
            headers = {"Authorization": f"Bearer {sign_checkout(mandate, proposal, private)}"}
            result = await client.post("/v1/envelopes", json=body, headers=headers)
            return result.json()["reason_code"]

        yield client, submit, remote


async def test_recovery_after_restart_then_signed_capture(gateway):
    client, submit, remote = gateway
    assert await submit() == "executor_failure"
    # Read through fresh services to prove the correlation survives a restart.
    deps.get_vault.cache_clear()
    deps.get_audit.cache_clear()
    result = await client.post(PATH)
    assert result.status_code == 200
    assert result.json() == {
        "mandate_id": "m-recovery",
        "status": "reconciled",
        "order_id": "order_recovered",
    }
    assert (await client.post(PATH)).json()["status"] == "already_recorded"
    assert await submit() == "order_already_requested"
    assert remote["calls"] == [
        ("POST", "/v1/orders"),
        ("GET", "/v1/orders"),
        ("GET", "/v1/orders/order_recovered"),
    ]
    assert (await client.get("/v1/mandates/m-recovery")).json()["payment_status"] is None
    raw = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "order_id": "order_recovered",
                        "id": "pay_verified",
                        "amount": 19900,
                        "currency": "INR",
                    }
                }
            },
        }
    ).encode()
    signature = hmac.digest(settings.RAZORPAY_WEBHOOK_SECRET.encode(), raw, "sha256").hex()
    for state in ("applied", "already_processed"):
        event = await client.post(
            "/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": signature}
        )
        assert event.json()["status"] == state
    assert (await client.get("/v1/mandates/m-recovery")).json()["payment_status"] == "captured"
    audit = deps.get_audit()
    assert [e.action for e in await audit.get_full_chain()] == [
        "checkout.execute",
        "checkout.reconcile",
        "checkout.execute",
        "webhook.apply",
    ]
    assert await audit.verify_chain()


async def test_auth_and_missing_reservation_do_not_call_provider(gateway):
    client, _, remote = gateway
    assert (await client.post(PATH, headers={"X-API-Key": "invalid"})).status_code == 401
    assert (await client.post(PATH)).status_code == 404
    assert not remote["calls"]


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "partial",
        "duplicate",
        "amount",
        "currency",
        "notes",
        "other_attempt",
        "wrong_id",
        "malformed",
        "truncated",
        "unavailable",
        "float",
        "changed",
        "unsafe_id",
    ],
)
async def test_inconclusive_lookup_keeps_reservation(gateway, fault):
    client, submit, remote = gateway
    assert await submit() == "executor_failure"
    items = remote["items"]
    saved = items[0]
    if fault == "absent":
        items.clear()
    elif fault == "partial":
        saved["receipt"] += "-extra"
    elif fault == "duplicate":
        items.append(saved | {"id": "order_second"})
    elif fault == "malformed":
        remote["page"] = {"count": 2, "items": items}
    elif fault == "truncated":
        items.extend([saved | {"receipt": "m-recovery-more"}] * 99)
    elif fault == "unavailable":
        remote["fault"] = True
    elif fault == "wrong_id":
        remote["by_id"] = saved | {"id": "order_other"}
    elif fault == "changed":
        remote["by_id"] = saved | {"amount": 19899}
    else:
        saved.update(
            {
                "amount": {"amount": 19899},
                "float": {"amount": 19900.0},
                "currency": {"currency": "USD"},
                "notes": {"notes": []},
                "other_attempt": {"notes": {"acit_attempt": "stale"}},
                "unsafe_id": {"id": "order_bad/other"},
            }[fault]
        )
    result = await client.post(PATH)
    assert result.status_code in {409, 502, 503}
    assert "do not leak" not in result.text
    assert await submit() == "order_already_requested"
    assert remote["calls"].count(("POST", "/v1/orders")) == 1
    assert not any(p.endswith("/other") for _, p in remote["calls"])
    assert (await deps.get_vault().get_reservation("m-recovery")).order_id is None
    assert await deps.get_audit().verify_chain()


async def test_reconcile_serializes_concurrent_recovery_and_ignores_partial_receipts(gateway):
    client, submit, remote = gateway
    assert await submit() == "executor_failure"
    remote["items"][0]["status"] = "paid"
    remote["items"].append({"id": "order_unrelated", "receipt": "m-recovery-2"})
    responses = await asyncio.gather(*(client.post(PATH) for _ in range(5)))
    states = [r.json()["status"] for r in responses]
    assert states.count("reconciled") == 1 and states.count("already_recorded") == 4
    assert remote["calls"] == [
        ("POST", "/v1/orders"),
        ("GET", "/v1/orders"),
        ("GET", "/v1/orders/order_recovered"),
    ]
    events = await deps.get_audit().get_full_chain()
    assert sum(row.action == "checkout.reconcile" for row in events) == 1
    assert (await client.get("/v1/mandates/m-recovery")).json()["payment_status"] is None
    assert await deps.get_audit().verify_chain()


async def test_cancelled_caller_does_not_interrupt_shared_recovery(gateway):
    client, submit, remote = gateway
    assert await submit() == "executor_failure"
    entered, release = asyncio.Event(), threading.Event()
    remote["gate"] = asyncio.get_running_loop(), entered, release
    first = asyncio.create_task(client.post(PATH))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        other = await asyncio.wait_for(client.post("/v1/mandates/other/reconcile"), timeout=5)
        assert other.status_code == 404
        follower = asyncio.create_task(client.post(PATH))
    finally:
        release.set()
    result = await asyncio.wait_for(follower, timeout=5)
    assert result.json()["status"] == "already_recorded"
    assert len(remote["calls"]) == 3
    assert await deps.get_audit().verify_chain()


async def test_recovery_checks_each_operator_confirmation(gateway):
    client, submit, _ = gateway
    assert await submit() == "executor_failure"
    correct, conflicting = await asyncio.gather(
        client.post(PATH, params={"expected_order_id": "order_recovered"}),
        client.post(PATH, params={"expected_order_id": "order_other"}),
    )
    assert correct.json()["status"] == "reconciled"
    assert conflicting.status_code == 409
    assert conflicting.json()["detail"] in {"order_mismatch", "order_conflict"}
    assert (await client.post(PATH)).json()["status"] == "already_recorded"
    assert await deps.get_audit().verify_chain()


async def test_concurrent_failure_is_one_attempt_and_does_not_cache_errors(gateway):
    from src.services.executor import LookupFailure
    from src.services.reconciliation import OrderReconciler

    _, submit, remote = gateway
    assert await submit() == "executor_failure"
    remote["fault"] = True
    reconciler = OrderReconciler()
    vault, audit = deps.get_vault(), deps.get_audit()
    executor = deps.get_executor(chaos=deps.get_chaos(), client=deps.get_razorpay_client())

    async def recover() -> None:
        with pytest.raises(LookupFailure, match="^provider_unavailable$"):
            await reconciler.reconcile("m-recovery", None, vault, executor, audit)

    await asyncio.gather(*(recover() for _ in range(8)))
    assert remote["calls"] == [("POST", "/v1/orders"), ("GET", "/v1/orders")]
    assert (await vault.get_reservation("m-recovery")).order_id is None
    remote["fault"] = False
    result = await reconciler.reconcile("m-recovery", None, vault, executor, audit)
    assert result.status == "reconciled"
    assert [e.outcome for e in await audit.get_full_chain()] == ["refusal", "refusal", "ok"]
    assert await audit.verify_chain()


async def test_reconciliation_rolls_back_with_audit(gateway, monkeypatch):
    client, submit, _ = gateway
    assert await submit() == "executor_failure"

    def unavailable(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(deps.get_audit(), "append_to", unavailable)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await client.post(PATH)
    assert (await client.post(PATH)).json()["status"] == "reconciled"
    assert await deps.get_audit().verify_chain()


async def test_legacy_reservation_requires_matching_operator_confirmation(gateway):
    """An upgraded pre-marker database must never adopt an ID by receipt alone."""
    import sqlite3
    from src.services.vault import Vault

    client, submit, remote = gateway
    db = deps.get_vault().db_path
    with sqlite3.connect(db) as old_db:
        old_db.execute("DROP TABLE acit_schema")  # Pre-marker files were unversioned.
        old_db.execute("DROP TABLE checkout_attempts")
        old_db.execute("INSERT INTO checkout_orders VALUES ('m-recovery', 19900, NULL)")
    deps.get_vault.cache_clear()
    remote["items"] = [
        {
            "entity": "order",
            "receipt": "m-recovery",
            "amount": 19900,
            "currency": "INR",
            "id": "order_recovered",
            "status": "created",
            "notes": [],
        }
    ]
    assert (await client.post(PATH)).json()["detail"] == "confirmation_required"
    assert not remote["calls"]
    conflicting = await client.post(PATH, params={"expected_order_id": "order_different"})
    assert conflicting.status_code == 409
    assert (await Vault(db).get_reservation("m-recovery")).order_id is None
    confirmed = await client.post(PATH, params={"expected_order_id": "order_recovered"})
    assert confirmed.json()["status"] == "reconciled"
    assert await submit() == "order_already_requested"
    assert all(method == "GET" for method, _ in remote["calls"])


async def test_changed_or_conflicting_reservation_rejects_stale_result(gateway):
    from src.services.vault import VaultError

    client, submit, remote = gateway
    vault = deps.get_vault()
    mandate = await vault.get_mandate("m-recovery")
    original = await vault.reserve_order(mandate, 19900)
    await vault.release_unsent_order(mandate.mandate_id)
    assert await submit() == "executor_failure"
    replacement = await vault.get_reservation(mandate.mandate_id)
    assert replacement.attempt_id and replacement.attempt_id != original.attempt_id
    with pytest.raises(VaultError, match="reservation_changed"):
        async with vault.bind_order(original, "order_stale"):
            pytest.fail("stale binding")
    assert (await client.post(PATH)).json()["status"] == "reconciled"
    with pytest.raises(VaultError, match="order_conflict"):
        async with vault.bind_order(replacement, "order_other"):
            pytest.fail("binding conflict")
    assert (await vault.get_reservation(mandate.mandate_id)).order_id == "order_recovered"


async def test_duplicate_provider_id_cannot_cross_mandates(gateway):
    client, submit, remote = gateway
    vault = deps.get_vault()
    other = (await vault.get_mandate("m-recovery")).model_copy(update={"mandate_id": "m-2"})
    await vault.store_mandate(other)
    await vault.reserve_order(other, 19900)
    await vault.record_order(other.mandate_id, "order_recovered")
    assert await submit() == "executor_failure"
    response = await client.post(PATH)
    assert response.status_code == 409 and response.json()["detail"] == "order_conflict"
    assert (await vault.get_reservation("m-recovery")).order_id is None
    assert await deps.get_audit().verify_chain()


@pytest.mark.parametrize(
    "reply",
    [
        {"receipt": "wrong"},
        {"notes": []},
        {"notes": {"acit_attempt": "wrong"}},
        {"id": "order_"},
        {"currency": "USD"},
        {"amount": 19900.0},
    ],
)
async def test_inconsistent_create_response_retains_recoverable_attempt(gateway, reply):
    client, submit, remote = gateway
    remote["reply"] = reply
    assert await submit() == "executor_failure"
    assert (await deps.get_vault().get_reservation("m-recovery")).order_id is None
    assert (await client.post(PATH)).json()["status"] == "reconciled"
    assert remote["calls"].count(("POST", "/v1/orders")) == 1


async def test_successful_checkout_uses_already_recorded_path(gateway):
    client, submit, remote = gateway
    remote["reply"] = {}
    assert await submit() is None
    assert (await client.post(PATH)).json()["status"] == "already_recorded"
    assert remote["calls"] == [("POST", "/v1/orders")]
    assert len(await deps.get_audit().get_full_chain()) == 1


@pytest.mark.parametrize(("operation", "borrows", "budget"), [("checkout", 4, 8), ("capture", 1, 5)])
async def test_signed_requests_bound_database_work(
    gateway, monkeypatch, operation, borrows, budget
) -> None:
    """Count work on the shared engine after startup, independent of runner speed."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.pool import Pool
    from src.demo import simulate_payment

    client, submit, remote = gateway
    remote["reply"] = {}
    await deps.get_audit().verify_chain()
    if operation == "capture":
        assert await submit() is None
        await deps.get_idempotency().seen("warm")
        monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_offline")
    loop_thread = threading.get_ident()
    writers: list[int] = []
    checkouts = statements = 0

    def borrow(*args: object) -> None:
        nonlocal checkouts
        checkouts += 1

    def execute(connection, cursor, statement, *args: object) -> None:
        nonlocal statements
        statements += 1
        if statement.startswith(("INSERT", "UPDATE", "BEGIN IMMEDIATE")):
            writers.append(threading.get_ident())

    event.listen(Pool, "checkout", borrow)
    event.listen(Engine, "before_cursor_execute", execute)
    try:
        if operation == "checkout":
            assert await submit() is None
        else:
            assert await simulate_payment(client, "order_recovered", 19900, "captured") == "applied"
    finally:
        event.remove(Pool, "checkout", borrow)
        event.remove(Engine, "before_cursor_execute", execute)

    assert remote["calls"] == [("POST", "/v1/orders")]
    assert await deps.get_audit().verify_chain()
    # Identity and policy each read once. Reservation and binding each write
    # in a separate transaction. Capture claims, updates and audits together.
    assert 0 < checkouts <= borrows, (checkouts, statements)
    assert 0 < statements <= budget
    assert writers and loop_thread not in writers


@pytest.mark.parametrize("withdraw", ["revoke", "deny"])
async def test_reservation_rechecks_authority_after_policy(gateway, monkeypatch, withdraw) -> None:
    """A concurrent change after policy must roll back the reservation before dispatch."""
    from src.services.vault import Reservation

    _, submit, remote = gateway
    vault = deps.get_vault()
    reserve = vault.reserve_order

    async def withdraw_then_reserve(mandate: Mandate, amount_paise: int) -> Reservation:
        if withdraw == "revoke":
            await vault.revoke_mandate(mandate.mandate_id)
        else:
            await vault.add_to_denylist(mandate.agent_id)
        return await reserve(mandate, amount_paise)

    monkeypatch.setattr(vault, "reserve_order", withdraw_then_reserve)
    assert await submit() == "mandate_invalid"
    assert remote["calls"] == []
    assert await vault.get_reservation("m-recovery") is None
    assert await deps.get_audit().verify_chain()


async def test_binding_checks_amount_and_marker_even_for_same_order(gateway) -> None:
    """A stale caller must not see a different reservation as a successful replay."""
    from dataclasses import replace

    from src.services.vault import VaultError

    vault = deps.get_vault()
    mandate = await vault.get_mandate("m-recovery")
    reservation = await vault.reserve_order(mandate, 19900)
    changed = (replace(reservation, amount_paise=19901), replace(reservation, attempt_id=None))
    for stale in changed:
        with pytest.raises(VaultError, match="reservation_changed"):
            async with vault.bind_order(stale, "order_test"):
                pytest.fail("stale claim")
    assert await vault.get_reservation(mandate.mandate_id) == reservation
    await vault.record_order(mandate.mandate_id, "order_test")
    async with vault.bind_order(reservation, "order_test") as session:
        assert session is None
    for stale in changed:
        with pytest.raises(VaultError, match="reservation_changed"):
            async with vault.bind_order(stale, "order_test"):
                pytest.fail("stale replay")


async def test_independent_engines_bind_and_append_only_once(gateway) -> None:
    """SQLite arbitrates callers that share neither a writer queue nor a recovery task."""
    from src.services.vault import Vault

    vault = deps.get_vault()
    audit = deps.get_audit()
    mandate = await vault.get_mandate("m-recovery")
    claim = await vault.reserve_order(mandate, 19900)
    other = Vault(vault.db_path)
    barrier = asyncio.Barrier(2)

    async def bind(writer: Vault) -> bool:
        await barrier.wait()
        return await writer.bind_and_audit(
            claim,
            "order_race",
            audit,
            {"action": "checkout.reconcile", "outcome": "ok", "mandate_id": "m-recovery"},
        )

    try:
        assert sorted(await asyncio.gather(bind(vault), bind(other))) == [False, True]
        assert (await other.get_reservation("m-recovery")).order_id == "order_race"
        assert len(await audit.get_full_chain()) == 1
        assert await audit.verify_chain()
    finally:
        await other.engine.dispose()


async def test_missing_agent_key_does_not_authorize_stored_bounds(gateway) -> None:
    """The Vault can contain imported bounds before an Agent key is registered."""
    from src.services.vault import VaultError

    vault = deps.get_vault()
    original = await vault.get_mandate("m-recovery")
    orphan = original.model_copy(update={"mandate_id": "orphan", "agent_id": "missing"})
    await vault.store_mandate(orphan)
    with pytest.raises(VaultError, match="invalid_signature"):
        await vault.authenticate_checkout("orphan", orphan, "no-key")
    with pytest.raises(VaultError, match="mandate_invalid"):
        await vault.authenticate_checkout("orphan", original, "no-key")


async def test_async_claim_still_composes_payment_and_audit(gateway) -> None:
    """Callers that already hold an async claim keep a single transaction."""
    vault = deps.get_vault()
    audit = deps.get_audit()
    store = deps.get_idempotency()
    mandate = await vault.get_mandate("m-recovery")
    await vault.reserve_order(mandate, 19900)
    await vault.record_order("m-recovery", "order_legacy")
    async with store.claim("evt_legacy") as session:
        assert session is not None
        await vault.apply_payment_update(
            session, "order_legacy", 19900, "INR", "captured", "pay_legacy"
        )
        await audit.log_entry({"action": "webhook.apply", "outcome": "captured"}, session=session)
        await session.rollback()
    assert not await store.seen("evt_legacy")
    assert (await vault.get_mandate("m-recovery")).payment_status is None
    assert await audit.get_full_chain() == []
