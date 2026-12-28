#!/usr/bin/env python
"""Integration tests for Razorpay webhook handler."""

import json
import sys

import pytest
from fastapi.testclient import TestClient

from src.api import dependencies as deps
from src.models.mandate import Mandate, Protocol
from src.services.audit import AuditLogger
from src.services.idempotency import IdempotencyStore
from src.services.vault import Vault


def _make_webhook_payload(
    event: str = "payment.captured",
    payment_id: str = "pay_test123",
    order_id: str = "order_test456",
    notes: dict | None = None,
):
    """Create a mock Razorpay webhook payload."""
    entity = {
        "id": payment_id,
        "entity": "payment",
        "amount": 1000,
        "currency": "INR",
        "status": "captured",
        "order_id": order_id,
        "method": "card",
        "captured": True,
        "created_at": 1699999999,
    }
    if notes is not None:
        entity["notes"] = notes
    return {
        "event": event,
        "created_at": 1699999999,
        "payload": {"payment": {"entity": entity}},
    }


def _sign_payload(body: str, secret: str) -> str:
    """Generate HMAC-SHA256 signature for testing."""
    import hashlib
    import hmac

    return hmac.new(
        key=secret.encode("utf-8"), msg=body.encode("utf-8"), digestmod=hashlib.sha256
    ).hexdigest()


def _future():
    from datetime import UTC, datetime, timedelta

    return datetime.now(UTC) + timedelta(days=3650)


def _mandate(*, mandate_id: str = "order_test456") -> Mandate:
    return Mandate(
        mandate_id=mandate_id,
        agent_id="agent-wh-1",
        protocol=Protocol.AP2,
        max_amount_paise=50_000,
        sku_allowlist=["SKU-001"],
        expires_at=_future(),
    )


async def _store_order(vault: Vault, mandate: Mandate) -> None:
    await vault.store_mandate(mandate)
    await vault.reserve_order(mandate, 1000)
    await vault.record_order(mandate.mandate_id, mandate.mandate_id)


@pytest.fixture(autouse=True)
def isolated_webhook_services(tmp_path):
    """One temp SQLite file for Vault, Audit, and idempotency."""
    from src.main import app

    db = tmp_path / "webhook.db"
    vault = Vault(db)
    audit = AuditLogger(db)
    store = IdempotencyStore(db)
    deps.get_idempotency.cache_clear()
    deps.get_vault.cache_clear()
    deps.get_audit.cache_clear()
    app.dependency_overrides[deps.get_idempotency] = lambda: store
    app.dependency_overrides[deps.get_vault] = lambda: vault
    app.dependency_overrides[deps.get_audit] = lambda: audit
    yield {"vault": vault, "audit": audit, "store": store}
    app.dependency_overrides.clear()
    deps.get_idempotency.cache_clear()
    deps.get_vault.cache_clear()
    deps.get_audit.cache_clear()


def _post_signed(client: TestClient, payload: dict, signature: str | None = None):
    body = json.dumps(payload)
    if signature is None:
        signature = _sign_payload(body, "test_webhook_secret")
    return client.post(
        "/webhooks/razorpay",
        content=body,
        headers={"X-Razorpay-Signature": signature},
    )


def test_webhook_valid_signature():
    """Signed payload with no stored Mandate is 2xx not_applied."""
    from src.main import app

    client = TestClient(app)
    response = _post_signed(client, _make_webhook_payload())

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_applied"
    assert body["reason"] == "mandate_not_found"


def test_webhook_invalid_signature():
    """Test webhook with invalid signature returns 401."""
    from src.main import app

    client = TestClient(app)

    payload = _make_webhook_payload()
    body = json.dumps(payload)
    # Wrong signature
    signature = "invalid_signature"

    response = client.post(
        "/webhooks/razorpay",
        content=body,
        headers={"X-Razorpay-Signature": signature},
    )

    assert response.status_code == 401
    assert "Invalid webhook signature" in response.json()["detail"]


def test_webhook_missing_signature():
    """Test webhook without signature header returns 400."""
    from src.main import app

    client = TestClient(app)

    payload = _make_webhook_payload()
    body = json.dumps(payload)

    response = client.post(
        "/webhooks/razorpay",
        content=body,
        # No X-Razorpay-Signature header
    )

    assert response.status_code == 400
    assert "Missing X-Razorpay-Signature header" in response.json()["detail"]


def test_webhook_idempotency():
    """Test webhook idempotency - duplicate payload returns already_processed."""
    from src.main import app

    client = TestClient(app)

    payload = _make_webhook_payload(payment_id="pay_idempotent123", order_id="order_idempotent123")
    body = json.dumps(payload)
    signature = _sign_payload(body, "test_webhook_secret")

    # First request
    response1 = client.post(
        "/webhooks/razorpay",
        content=body,
        headers={"X-Razorpay-Signature": signature},
    )
    assert response1.status_code == 200
    assert response1.json()["status"] == "not_applied"

    # Second request with same payload (same order_id -> same event key)
    response2 = client.post(
        "/webhooks/razorpay",
        content=body,
        headers={"X-Razorpay-Signature": signature},
    )
    assert response2.status_code == 200
    assert response2.json()["status"] == "already_processed"


def test_webhook_different_events_different_idempotency():
    """Test different events with same payment get different idempotency keys."""
    from src.main import app

    client = TestClient(app)

    # Event 1: payment.captured
    payload1 = _make_webhook_payload(
        event="payment.captured", payment_id="pay_same", order_id="order_same"
    )
    body1 = json.dumps(payload1)
    sig1 = _sign_payload(body1, "test_webhook_secret")

    response1 = client.post(
        "/webhooks/razorpay",
        content=body1,
        headers={"X-Razorpay-Signature": sig1},
    )
    assert response1.status_code == 200
    assert response1.json()["status"] == "not_applied"

    # Event 2: payment.failed (different event type, same payment)
    payload2 = _make_webhook_payload(
        event="payment.failed", payment_id="pay_same", order_id="order_same"
    )
    body2 = json.dumps(payload2)
    sig2 = _sign_payload(body2, "test_webhook_secret")

    response2 = client.post(
        "/webhooks/razorpay",
        content=body2,
        headers={"X-Razorpay-Signature": sig2},
    )
    assert response2.status_code == 200
    assert response2.json()["status"] == "not_applied"


def test_webhook_captured_updates_mandate_and_writes_audit(isolated_webhook_services):
    """Signed payment.captured applies Mandate state and a chained Audit row."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    mandate = _mandate(mandate_id="order_test456")
    asyncio.run(_store_order(vault, mandate))

    client = TestClient(app)
    response = _post_signed(
        client,
        _make_webhook_payload(
            event="payment.captured",
            payment_id="pay_apply_1",
            order_id="order_test456",
        ),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "applied"

    stored = asyncio.run(vault.get_mandate("order_test456"))
    assert stored is not None
    assert stored.payment_status == "captured"
    assert stored.last_payment_id == "pay_apply_1"

    chain = asyncio.run(audit.get_chain("order_test456"))
    assert len(chain) == 1
    assert chain[0].action == "webhook.apply"
    assert chain[0].outcome == "captured"
    assert chain[0].mandate_id == "order_test456"
    assert chain[0].agent_id == "agent-wh-1"
    assert "pay_apply_1" in (chain[0].metadata_json or "")
    assert asyncio.run(audit.verify_chain()) is True


def test_webhook_captured_redelivery_is_single_apply(isolated_webhook_services):
    """Same signed event twice: one Mandate update, one Audit row, 2xx duplicate."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="order_test456")))

    client = TestClient(app)
    payload = _make_webhook_payload(
        event="payment.captured",
        payment_id="pay_dup_1",
        order_id="order_test456",
    )
    first = _post_signed(client, payload)
    second = _post_signed(client, payload)

    assert first.status_code == 200
    assert first.json()["status"] == "applied"
    assert second.status_code == 200
    assert second.json()["status"] == "already_processed"

    stored = asyncio.run(vault.get_mandate("order_test456"))
    assert stored is not None
    assert stored.payment_status == "captured"
    assert stored.last_payment_id == "pay_dup_1"
    assert len(asyncio.run(audit.get_chain("order_test456"))) == 1
    assert asyncio.run(audit.verify_chain()) is True


def test_webhook_tampered_signature_leaves_state_untouched(isolated_webhook_services):
    """401 on bad HMAC: no Mandate change, no Audit, event unmarked."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    store = isolated_webhook_services["store"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="order_test456")))

    client = TestClient(app)
    payload = _make_webhook_payload(
        event="payment.captured",
        payment_id="pay_tamper_1",
        order_id="order_test456",
    )
    response = _post_signed(client, payload, signature="deadbeef" * 8)

    assert response.status_code == 401
    assert "Invalid webhook signature" in response.json()["detail"]

    stored = asyncio.run(vault.get_mandate("order_test456"))
    assert stored is not None
    assert stored.payment_status is None
    assert stored.last_payment_id is None
    assert asyncio.run(audit.get_chain("order_test456")) == []
    assert asyncio.run(store.seen("payment.captured:pay_test123")) is False


def test_webhook_unknown_event_type_is_not_applied(isolated_webhook_services):
    """Unknown event type is 2xx not_applied and does not change Mandate/Audit."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="order_test456")))

    client = TestClient(app)
    response = _post_signed(
        client,
        _make_webhook_payload(event="invoice.paid", order_id="order_test456"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_applied"
    assert body["reason"] == "unknown_event"

    stored = asyncio.run(vault.get_mandate("order_test456"))
    assert stored is not None
    assert stored.payment_status is None
    assert asyncio.run(audit.get_chain("order_test456")) == []


def test_webhook_non_dict_payment_is_not_applied():
    """Nested non-dict payment is 2xx not_applied, never 500."""
    from src.main import app

    client = TestClient(app)
    response = _post_signed(
        client,
        {"event": "payment.captured", "created_at": 1699999999, "payload": {"payment": "x"}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_applied"
    assert body["reason"] == "mandate_not_found"


def test_webhook_unknown_mandate_is_not_applied(isolated_webhook_services):
    """Missing Mandate is 2xx with an explicit not-applied reason, never 500."""
    from src.main import app

    client = TestClient(app)
    response = _post_signed(
        client,
        _make_webhook_payload(
            event="payment.failed",
            payment_id="pay_missing",
            order_id="order_does_not_exist",
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_applied"
    assert body["reason"] == "mandate_not_found"


@pytest.mark.parametrize(
    "raw",
    [
        '{"event": "payment.captured",',
        pytest.param(
            '{"amount": ' + "9" * (sys.get_int_max_str_digits() + 1) + "}",
            id="integer-exceeds-decoder-limit",
            marks=pytest.mark.skipif(
                not sys.get_int_max_str_digits(), reason="Python integer limit disabled"
            ),
        ),
    ],
)
def test_webhook_malformed_json_after_valid_signature(isolated_webhook_services, raw: str) -> None:
    """Malformed JSON after a valid HMAC is 2xx error and does not mark."""
    import asyncio

    from src.main import app

    store = isolated_webhook_services["store"]
    signature = _sign_payload(raw, "test_webhook_secret")

    client = TestClient(app)
    response = client.post(
        "/webhooks/razorpay",
        content=raw,
        headers={"X-Razorpay-Signature": signature},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert body["reason"] == "malformed_json"
    assert asyncio.run(store.seen("payment.captured:pay_test123")) is False


def test_webhook_ignores_notes_for_unrelated_order(isolated_webhook_services):
    """A payment for a different order cannot update this Mandate via notes."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="man_notes_1")))

    client = TestClient(app)
    response = _post_signed(
        client,
        _make_webhook_payload(
            event="payment.failed",
            payment_id="pay_notes_1",
            order_id="order_unrelated",
            notes={"mandate_id": "man_notes_1"},
        ),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "not_applied"
    stored = asyncio.run(vault.get_mandate("man_notes_1"))
    assert stored is not None
    assert stored.payment_status is None
    assert stored.last_payment_id is None


def test_late_payment_failed_does_not_overwrite_captured(isolated_webhook_services):
    """A payment.failed event that arrives after payment.captured must leave captured in place."""
    import asyncio

    from src.main import app

    vault = isolated_webhook_services["vault"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="order_captured_first")))

    client = TestClient(app)
    captured = _post_signed(
        client,
        _make_webhook_payload(
            event="payment.captured",
            payment_id="pay_captured_keep",
            order_id="order_captured_first",
        ),
    )
    assert captured.status_code == 200
    assert captured.json()["status"] == "applied"

    failed = _post_signed(
        client,
        _make_webhook_payload(
            event="payment.failed",
            payment_id="pay_late_fail",
            order_id="order_captured_first",
        ),
    )
    assert failed.status_code == 200
    assert failed.json() == {"status": "not_applied", "reason": "already_captured"}

    stored = asyncio.run(vault.get_mandate("order_captured_first"))
    assert stored is not None
    assert stored.payment_status == "captured"
    assert stored.last_payment_id == "pay_captured_keep"


def test_failed_apply_releases_claim_so_retry_can_apply(isolated_webhook_services, monkeypatch):
    """If apply raises after the event is claimed, the claim is released for a retry."""
    import asyncio

    from fastapi.testclient import TestClient as FastAPITestClient

    from src.main import app

    vault = isolated_webhook_services["vault"]
    store = isolated_webhook_services["store"]
    asyncio.run(_store_order(vault, _mandate(mandate_id="order_retry_apply")))

    calls = {"n": 0}
    real = __import__(
        "src.services.webhook_apply", fromlist=["apply_verified_event"]
    ).apply_verified_event

    async def boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated write failure")
        return await real(*args, **kwargs)

    monkeypatch.setattr("src.main.apply_verified_event", boom)

    payload = _make_webhook_payload(
        event="payment.captured",
        payment_id="pay_retry_1",
        order_id="order_retry_apply",
    )
    event_id = "payment.captured:pay_retry_1"

    failing_client = FastAPITestClient(app, raise_server_exceptions=False)
    first = _post_signed(failing_client, payload)
    assert first.status_code == 500
    assert asyncio.run(store.seen(event_id)) is False

    second = _post_signed(failing_client, payload)
    assert second.status_code == 200
    assert second.json()["status"] == "applied"
    stored = asyncio.run(vault.get_mandate("order_retry_apply"))
    assert stored is not None
    assert stored.payment_status == "captured"
    assert stored.last_payment_id == "pay_retry_1"
    assert asyncio.run(store.seen(event_id)) is True


def test_capture_before_order_id_is_saved_can_be_retried(isolated_webhook_services):
    import asyncio
    from src.main import app

    vault = isolated_webhook_services["vault"]
    mandate = _mandate(mandate_id="man_early")
    asyncio.run(vault.store_mandate(mandate))
    asyncio.run(vault.reserve_order(mandate, 1000))
    payload = _make_webhook_payload(order_id="order_early", payment_id="pay_early")
    client = TestClient(app)
    early = _post_signed(client, payload)
    assert early.status_code == 503
    assert early.json()["reason"] == "order_pending"
    assert not asyncio.run(isolated_webhook_services["store"].seen("payment.captured:pay_early"))
    assert asyncio.run(vault.get_mandate("man_early")).payment_status is None

    asyncio.run(vault.record_order("man_early", "order_early"))
    assert _post_signed(client, payload).json()["status"] == "applied"
    assert _post_signed(client, payload).json()["status"] == "already_processed"
    assert asyncio.run(vault.get_mandate("man_early")).payment_status == "captured"
    assert len(asyncio.run(isolated_webhook_services["audit"].get_chain("man_early"))) == 1


def test_provider_order_mapping_and_event_ids(isolated_webhook_services) -> None:
    """Razorpay payment IDs differ from order IDs and Mandate IDs."""
    import asyncio
    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    mandate = _mandate(mandate_id="man-bound")

    async def prepare() -> None:
        await vault.store_mandate(mandate)
        await vault.reserve_order(mandate, 1000)
        await vault.record_order(mandate.mandate_id, "order_bound")

    asyncio.run(prepare())
    client = TestClient(app)

    def send(event: str, payment: str, event_id: str, amount: int = 1000) -> dict:
        body = _make_webhook_payload(event=event, payment_id=payment, order_id="order_bound")
        body["payload"]["payment"]["entity"].update(amount=amount, notes=[])
        raw = json.dumps(body)
        return client.post(
            "/webhooks/razorpay",
            content=raw,
            headers={
                "X-Razorpay-Signature": _sign_payload(raw, "test_webhook_secret"),
                "X-Razorpay-Event-Id": event_id,
            },
        ).json()

    assert send("payment.captured", "pay_bad", "evt_bad", 900)["reason"] == "order_mismatch"
    assert send("payment.failed", "pay_1", "evt_1")["status"] == "applied"
    assert send("payment.failed", "pay_1", "evt_1")["status"] == "already_processed"
    assert send("payment.failed", "pay_2", "evt_2")["status"] == "applied"
    assert send("payment.captured", "pay_3", "evt_3")["status"] == "applied"
    assert asyncio.run(vault.get_mandate("man-bound")).last_payment_id == "pay_3"
    rows = asyncio.run(audit.get_chain("man-bound"))
    assert [row.outcome for row in rows] == ["failed", "failed", "captured"]
    assert json.loads(rows[-1].metadata_json)["order_id"] == "order_bound"
    assert asyncio.run(audit.verify_chain())


def test_payment_and_event_roll_back_if_audit_cannot_append(
    isolated_webhook_services,
    monkeypatch,
) -> None:
    import asyncio
    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    store = isolated_webhook_services["store"]
    asyncio.run(_store_order(vault, _mandate()))

    async def unavailable(*args, **kwargs):
        raise OSError("storage unavailable")

    client = TestClient(app, raise_server_exceptions=False)
    payload = _make_webhook_payload()
    with monkeypatch.context() as fault:
        fault.setattr(audit, "log_entry", unavailable)
        assert _post_signed(client, payload).status_code == 500
    assert not asyncio.run(store.seen("payment.captured:pay_test123"))
    assert asyncio.run(vault.get_mandate("order_test456")).payment_status is None
    assert _post_signed(client, payload).json()["status"] == "applied"
    assert [row.outcome for row in asyncio.run(audit.get_full_chain())] == ["captured"]


@pytest.mark.parametrize(
    "amount", [1000.0, "1000", True, None, -1, 0, 2**63, -(2**63) - 1]
)
def test_invalid_payment_amount_cannot_change_a_saved_order(
    isolated_webhook_services, amount: object
) -> None:
    """JSON floats compare equal to integers in Python. Only integer paise may settle."""
    import asyncio
    from src.main import app

    vault = isolated_webhook_services["vault"]
    audit = isolated_webhook_services["audit"]
    asyncio.run(_store_order(vault, _mandate()))
    payload = _make_webhook_payload()
    payload["payload"]["payment"]["entity"]["amount"] = amount
    client = TestClient(app)
    response = _post_signed(client, payload)
    assert response.status_code == 200
    assert response.json() == {"status": "not_applied", "reason": "order_mismatch"}
    assert _post_signed(client, payload).json()["status"] == "already_processed"
    saved = asyncio.run(vault.get_mandate("order_test456"))
    assert saved.payment_status is None and saved.last_payment_id is None
    assert asyncio.run(audit.get_full_chain()) == []
    valid = _make_webhook_payload(payment_id="pay_valid")
    assert _post_signed(client, valid).json()["status"] == "applied"
    assert len(asyncio.run(audit.get_full_chain())) == 1


@pytest.mark.parametrize(
    ("amount", "reason"),
    [
        (2**63 - 1, "mandate_not_found"),
        (2**63, "order_mismatch"),
        (-(2**63) - 1, "order_mismatch"),
        (1000.0, "order_mismatch"),
    ],
)
def test_payment_amount_during_order_binding(
    isolated_webhook_services, amount: object, reason: str
) -> None:
    """An invalid amount cannot be a pending-order match or overflow a SQLite bind."""
    import asyncio
    from src.main import app

    vault = isolated_webhook_services["vault"]
    mandate = _mandate()
    asyncio.run(vault.store_mandate(mandate))
    asyncio.run(vault.reserve_order(mandate, 1000))
    payload = _make_webhook_payload()
    payload["payload"]["payment"]["entity"]["amount"] = amount
    response = _post_signed(TestClient(app, raise_server_exceptions=False), payload)
    assert response.status_code == 200
    assert response.json() == {"status": "not_applied", "reason": reason}
    assert asyncio.run(vault.get_mandate(mandate.mandate_id)).payment_status is None
    assert asyncio.run(isolated_webhook_services["audit"].get_full_chain()) == []
