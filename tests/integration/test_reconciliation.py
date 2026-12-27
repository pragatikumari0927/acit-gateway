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

    async def unavailable(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(deps.get_audit(), "log_entry", unavailable)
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
