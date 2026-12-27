"""Request telemetry. Never copy request data, exception text or SDK payloads into signals."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.telemetry import TelemetryConfig
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config import settings

# FastAPI's native spans include the raw URL and query if a global provider is installed.
# Do not allow a second telemetry path outside the allowlisted one below.
NO_AUTO_TELEMETRY = TelemetryConfig(
    auto_configure=False,
    tracing=False,
    metrics=False,
    logs=False,
    operation_spans=False,
)
registry = CollectorRegistry()
_requests = Counter(
    "acit_http_requests",
    "HTTP requests by route and status.",
    ["method", "route", "status"],
    registry=registry,
)
_duration = Histogram(
    "acit_http_request_duration_seconds",
    "Time through the final response body.",
    ["route"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
    registry=registry,
)
_outcomes = Counter(
    "acit_operations",
    "Gateway decisions independent of HTTP status.",
    ["operation", "outcome"],
    registry=registry,
)


class Operation(StrEnum):
    CHECKOUT = "checkout"
    WEBHOOK = "webhook"
    RECONCILE = "reconcile"


# A refusal uses the Gateway's reason_code. Only known codes may become labels,
# even if a future adapter returns external text.
_OUTCOMES = {
    Operation.CHECKOUT: frozenset(
        """
        allowed missing_envelope idpi_detected unknown_protocol missing_expires_at
        missing_required_field invalid_envelope mandate_invalid invalid_signature over_limit
        sku_not_allowed invented_price insufficient_inventory amount_too_small dark_pattern
        empty_cart invented_discount total_mismatch unsupported_currency order_already_requested
        executor_failure
    """.split()
    ),
    Operation.WEBHOOK: {"applied", "already_processed", "not_applied", "retry"},
    Operation.RECONCILE: {"reconciled", "already_recorded", "failed"},
}
_log = logging.getLogger("acit.request")
_log.addHandler(logging.StreamHandler())
_log.propagate = False
_log.setLevel(logging.INFO)
_resource = Resource({"service.name": "acit-gateway"})
# Give requests valid correlation IDs even when exporting is disabled.
_local = TracerProvider(resource=_resource, sampler=ALWAYS_OFF, shutdown_on_exit=False).get_tracer(
    "acit"
)


def metrics(request: Request) -> Response:
    """Expose only the Gateway registry to a dedicated scraper."""
    if not settings.METRICS_TOKEN:
        raise HTTPException(404)
    expected = f"Bearer {settings.METRICS_TOKEN}".encode()
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})
    return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})


@asynccontextmanager
async def tracing(app: FastAPI) -> AsyncIterator[None]:
    """One bounded export queue per lifespan. No global tracer or network by default."""
    server_log = logging.getLogger("uvicorn.error")

    def scrubber(record: logging.LogRecord) -> bool:
        # The ASGI server logs the original exception again after the response. SQL
        # parameters and provider messages can be in that traceback.
        if record.msg == "Exception in ASGI application\n":
            record.exc_info = None
            record.exc_text = None
        return True

    server_log.addFilter(scrubber)
    try:
        if settings.OTLP_TRACES_ENDPOINT:
            async with _export_spans(app):
                yield
        else:
            yield
    finally:
        server_log.removeFilter(scrubber)


@asynccontextmanager
async def _export_spans(app: FastAPI) -> AsyncIterator[None]:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(resource=_resource, sampler=ALWAYS_ON, shutdown_on_exit=False)
    exporter = OTLPSpanExporter(endpoint=settings.OTLP_TRACES_ENDPOINT, timeout=2)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    app.state.tracer = provider.get_tracer("acit")
    try:
        yield
    finally:
        del app.state.tracer
        await asyncio.to_thread(provider.shutdown)


@contextmanager
def operation(request: Request, name: Operation) -> Iterator[Callable[[str], None]]:
    """Time the domain operation and attach its bounded result to the request."""
    tracer = getattr(request.app.state, "tracer", _local)
    with tracer.start_as_current_span(
        f"acit.{name}", record_exception=False, set_status_on_exception=False
    ) as span:

        def finish(outcome: str) -> None:
            outcome = outcome if outcome in _OUTCOMES[name] else "other"
            request.state.outcome = outcome
            request.state.operation = name.value
            span.set_attribute("acit.outcome", outcome)
            _outcomes.labels(name.value, outcome).inc()
            if outcome in {"executor_failure", "failed", "retry"}:
                span.set_status(trace.StatusCode.ERROR)

        try:
            yield finish
        except Exception:
            span.set_status(trace.StatusCode.ERROR)
            raise


class ObserveRequests:
    """Stream ASGI messages unchanged except for response correlation and timing headers."""

    def __init__(self, app: ASGIApp, routes: dict[int, str]):
        self.app = app
        self.routes = routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/metrics":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        method = scope["method"]
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            method = "OTHER"
        request_id = secrets.token_hex(16)
        # Only accept W3C traceparent. Never import baggage, tracestate or a caller's log ID.
        parents = Headers(scope=scope).getlist("traceparent")
        parent = TraceContextTextMapPropagator().extract(
            {"traceparent": parents[0]} if len(parents) == 1 else {}, context=Context()
        )
        gateway = scope["app"]
        tracer = getattr(gateway.state, "tracer", _local)
        with tracer.start_as_current_span(
            method,
            context=parent,
            kind=trace.SpanKind.SERVER,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            context = span.get_span_context()
            trace_id = (
                trace.format_trace_id(context.trace_id)
                if context.is_valid
                else secrets.token_hex(16)
            )
            status = 0

            async def respond(message: Message) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                    headers = MutableHeaders(scope=message)
                    headers["X-Process-Time"] = str(perf_counter() - started)
                    headers["X-Request-ID"] = request_id
                    headers["X-Trace-ID"] = trace_id
                await send(message)

            try:
                await self.app(scope, receive, respond)
            except asyncio.CancelledError:
                status = 499
                raise
            except Exception as exc:
                span.set_status(trace.StatusCode.ERROR)
                scope.setdefault("state", {})["error_type"] = type(exc).__name__
                if not status:
                    await PlainTextResponse("Internal Server Error", 500)(scope, receive, respond)
                raise
            finally:
                route = self.routes.get(id(scope.get("route")), "unmatched")
                if scope["app"] is not gateway:
                    route = "/mcp"
                _complete(
                    span,
                    request_id,
                    trace_id,
                    method,
                    route,
                    status,
                    perf_counter() - started,
                    scope,
                )


def _complete(
    span: trace.Span,
    request_id: str,
    trace_id: str,
    method: str,
    route: str,
    status: int,
    elapsed: float,
    scope: Scope,
) -> None:
    _requests.labels(method, route, str(status)).inc()
    _duration.labels(route).observe(elapsed)
    span.update_name(f"{method} {route}")
    span.set_attributes(
        {
            "http.route": route,
            "http.request.method": method,
            "http.response.status_code": status,
            "acit.request_id": request_id,
        }
    )
    if status >= 500:
        span.set_status(trace.StatusCode.ERROR)
    state = scope.get("state", {})
    fields = {key: state[key] for key in ("operation", "outcome", "error_type") if key in state}
    for key, value in fields.items():
        span.set_attribute(f"acit.{key}", value)
    level = logging.ERROR if status >= 500 or "error_type" in fields else logging.INFO
    if level == logging.INFO and fields.get("outcome") in {"executor_failure", "failed"}:
        level = logging.WARNING
    if level >= logging.getLevelNamesMapping().get(settings.LOG_LEVEL.upper(), logging.INFO):
        _log.log(
            level,
            json.dumps(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "level": logging.getLevelName(level),
                    "event": "http.request",
                    "method": method,
                    "route": route,
                    "status": status,
                    "duration_ms": round(elapsed * 1000, 3),
                    "request_id": request_id,
                    "trace_id": trace_id,
                    **fields,
                }
            ),
        )
