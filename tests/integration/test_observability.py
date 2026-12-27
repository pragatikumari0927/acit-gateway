"""Check telemetry at the HTTP boundary, without a collector or provider network."""

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ValidationError

from src.config import Settings, settings
from src.main import app
from src.observability import tracing


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'observe.db'}")
    monkeypatch.setattr(settings, "LOG_LEVEL", "INFO")
    monkeypatch.setattr(logging.getLogger("acit.request"), "propagate", True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as http,
    ):
        yield http


@pytest.mark.asyncio
async def test_scrape_is_opt_in_and_independent(client, monkeypatch):
    assert (await client.get("/metrics")).status_code == 404
    assert "/metrics" not in app.openapi()["paths"]
    monkeypatch.setattr(settings, "METRICS_TOKEN", "observer-only")
    for token in ("", settings.API_KEY, settings.AUDIT_ADMIN_API_KEY):
        response = await client.get("/metrics", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    auth = {"Authorization": "Bearer observer-only"}
    response = await client.get("/metrics", headers=auth)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
    assert "acit_http_requests_total" in response.text
    assert "observer-only" not in response.text and "/metrics" not in response.text
    assert (await client.get("/v1/mandates/xyz", headers=auth)).status_code == 401


def test_scrape_secret_cannot_reuse_payment_credentials():
    for secret in (
        settings.API_KEY,
        settings.AUDIT_ADMIN_API_KEY,
        settings.RAZORPAY_KEY_SECRET,
        settings.RAZORPAY_WEBHOOK_SECRET,
    ):
        with pytest.raises(ValidationError):
            Settings(METRICS_TOKEN=secret)


@pytest.mark.asyncio
async def test_request_isolation_and_bounded_labels(client, caplog, monkeypatch):
    monkeypatch.setattr(settings, "METRICS_TOKEN", "observer-only")
    parent = "1234567890abcdef" * 2
    responses = await asyncio.gather(
        *(
            client.get(
                f"/v1/mandates/private-{i}?secret=unlisted",
                headers={
                    "X-Request-ID": "untrusted",
                    "X-API-Key": settings.API_KEY,
                    "traceparent": f"00-{parent}-{i:016x}-01",
                    "tracestate": "private=untrusted",
                },
            )
            for i in range(1, 6)
        )
    )
    assert all(r.status_code == 404 for r in responses)
    assert all(r.headers["X-Trace-ID"] == parent for r in responses)
    ids = {r.headers["X-Request-ID"] for r in responses}
    assert len(ids) == 5 and all(re.fullmatch("[a-f0-9]{32}", key) for key in ids)
    assert all(float(r.headers["X-Process-Time"]) > 0 for r in responses)
    unknown = await client.request("CUSTOMPRIVATE", "/private-404", headers={"traceparent": "bad"})
    assert re.fullmatch("[a-f0-9]{32}", unknown.headers["X-Trace-ID"])
    metrics = (await client.get("/metrics", headers={"Authorization": "Bearer observer-only"})).text
    logs = "\n".join(caplog.messages)
    records = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
    assert {r["request_id"] for r in records if r["trace_id"] == parent} == ids
    assert any(r["route"] == "/v1/mandates/{mandate_id}" for r in records)
    assert 'route="unmatched"' in metrics and 'route="/v1/mandates/{mandate_id}"' in metrics
    assert parent not in metrics and "acit_http_request_duration_seconds_bucket" in metrics
    for value in ("private-", "CUSTOMPRIVATE", "unlisted", "untrusted", settings.API_KEY):
        assert value not in logs + metrics


@asynccontextmanager
async def capture_traces():
    exporter = InMemorySpanExporter()
    with (
        patch.object(settings, "OTLP_TRACES_ENDPOINT", "http://collector/v1/traces"),
        patch(
            "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter",
            return_value=exporter,
        ),
    ):
        async with tracing(app):
            yield exporter


@pytest.mark.asyncio
async def test_failure_has_safe_correlated_telemetry(client, caplog):
    with patch("src.main.apply_verified_event", side_effect=RuntimeError("private-payload")), patch(
        "src.main.verify_razorpay_webhook_signature", return_value=True
    ):
        async with capture_traces() as exporter:
            response = await client.post(
                "/webhooks/razorpay", json={}, headers={"X-Razorpay-Signature": "private-signature"}
            )
    child, server_span = exporter.get_finished_spans()
    for span in (child, server_span):
        assert not span.events and not span.status.is_ok
        assert "private-" not in span.to_json()
    assert response.status_code == 500
    logs = "\n".join(caplog.messages)
    assert response.headers["X-Trace-ID"] in logs and response.headers["X-Request-ID"] in logs
    assert "private-" not in response.text + logs
    assert '"error_type": "RuntimeError"' in logs
    server = logging.getLogger("uvicorn.error")
    with caplog.at_level(logging.ERROR):
        server.error("Exception in ASGI application\n", exc_info=RuntimeError("private-error"))
    assert "private-error" not in caplog.text


@pytest.mark.asyncio
async def test_trace_export_correlates_domain_refusal_without_request_data(client, monkeypatch):
    monkeypatch.setattr(settings, "METRICS_TOKEN", "observer-only")
    parent = "a1" * 16
    headers = {
        "traceparent": f"00-{parent}-0123456789abcdef-01",
        "tracestate": "user=private-state",
        "baggage": "session=private-session",
        "X-API-Key": settings.API_KEY,
        "Authorization": "Bearer private-jwt",
    }
    proposal = {
        "merchant_id": "private-merchant",
        "mandate_id": "private-mandate",
        "items": [],
        "quoted_total_paise": 0,
        "copy": ["private-body"],
    }
    async with capture_traces() as exporter:
        response = await client.post(
            "/v1/checkout/execute?user=private-operator",
            headers=headers,
            json={"proposal": proposal},
        )
    assert response.status_code == 200 and response.json()["reason_code"] == "missing_envelope"
    assert response.headers["X-Trace-ID"] == parent
    child, server = exporter.get_finished_spans()
    assert server.name == "POST /v1/checkout/execute"
    assert server.parent.span_id == 0x0123456789ABCDEF
    assert server.attributes["acit.request_id"] == response.headers["X-Request-ID"]
    assert server.attributes["acit.outcome"] == "missing_envelope"
    assert child.name == "acit.checkout" and child.parent.span_id == server.context.span_id
    metrics = (await client.get("/metrics", headers={"Authorization": "Bearer observer-only"})).text
    assert 'acit_operations_total{operation="checkout",outcome="missing_envelope"}' in metrics
    for value in ("private-", settings.API_KEY):
        assert value not in server.to_json() + child.to_json() + metrics
    assert not hasattr(app.state, "tracer")


@pytest.mark.parametrize("url", ["file:///tmp/x", "https://user:secret@example.test/traces", "bad"])
def test_invalid_export_endpoint_rejected(url):
    with pytest.raises(ValidationError):
        Settings(OTLP_TRACES_ENDPOINT=url)


@pytest.mark.asyncio
async def test_no_implicit_fastapi_span_with_raw_url(client):
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    ambient = TracerProvider(resource=Resource({}), shutdown_on_exit=False)
    exported = InMemorySpanExporter()
    ambient.add_span_processor(SimpleSpanProcessor(exported))
    with patch("opentelemetry.trace.get_tracer_provider", return_value=ambient):
        response = await client.get("/v1/mandates/private-mandate?merchant_id=private")
    ambient.shutdown()
    assert response.status_code == 401
    assert exported.get_finished_spans() == ()


@pytest.mark.asyncio
async def test_correlation_when_sdk_is_disabled(client, monkeypatch):
    from opentelemetry.trace import NoOpTracer

    monkeypatch.setattr(app.state, "tracer", NoOpTracer(), raising=False)
    first = await client.get("/health")
    second = await client.get("/health")
    assert first.headers["X-Trace-ID"] != second.headers["X-Trace-ID"]
    assert int(first.headers["X-Trace-ID"], 16) > 0
