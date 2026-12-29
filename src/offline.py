"""Isolated FastAPI and SDK transport for the dashboard and benchmark CLIs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Any
from unittest.mock import patch
from urllib.parse import SplitResult, parse_qs, urlsplit

import httpx

from src.demo import require


class OfflineOrders:
    """Simulate only the provider HTTP boundary. An accepted POST can lose its reply."""

    def __init__(self, lost_receipt: str | None = None) -> None:
        self.lost_receipt = lost_receipt
        self._lock = Lock()
        self.orders: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    def send(self, request: Any, **kwargs: Any) -> httpx.Response:
        """Reject unexpected SDK calls and keep all test data in this process."""
        url = urlsplit(request.url)
        require(
            url.scheme == "https" and url.netloc == "api.razorpay.com", "Unexpected SDK destination"
        )
        # SDK requests arrive on worker threads. Count every dispatch, even
        # a duplicate that the Gateway should have prevented.
        with self._lock:
            return self._respond(request, url)

    def _respond(self, request: Any, url: SplitResult) -> httpx.Response:
        self.calls.append(request.method)
        if request.method == "POST" and url.path == "/v1/orders":
            body = json.loads(request.body)
            receipt = body["receipt"]
            require(receipt not in self.orders, "Duplicate Orders POST")
            order = dict(body, id=f"order_{receipt}", entity="order", status="created")
            self.orders[receipt] = order
            if receipt == self.lost_receipt:
                raise TimeoutError("Simulated loss after provider acceptance")
            return httpx.Response(200, json=order)
        require(request.method == "GET", "Unexpected SDK method")
        if self.lost_receipt is None:
            raise RuntimeError("Unexpected provider lookup")
        recovered = self.orders[self.lost_receipt]
        if url.path == "/v1/orders":
            require(parse_qs(url.query).get("receipt") == [self.lost_receipt], "Wrong receipt")
            return httpx.Response(
                200, json={"entity": "collection", "count": 1, "items": [recovered]}
            )
        require(url.path == f"/v1/orders/{recovered['id']}", "Wrong order ID")
        return httpx.Response(200, json=recovered)


@asynccontextmanager
async def offline_client(
    database: Path | str, provider: OfflineOrders
) -> AsyncIterator[httpx.AsyncClient]:
    """Run in an isolated CLI process after configure_offline, one app lifespan at a time."""
    from src.config import settings

    require(settings.RAZORPAY_KEY_ID == "rzp_test_offline", "Offline configuration required")
    from src.api.dependencies import get_engine, get_razorpay_client
    from src.main import app

    # Intercept this SDK session only. The isolated telemetry demo also uses
    # requests for OTLP, on a separate session with no provider credentials.
    sdk: Any = get_razorpay_client()
    url = f"sqlite:///{database}" if isinstance(database, Path) else database
    with (
        patch.object(settings, "DATABASE_URL", url),
        patch.object(sdk.session, "send", new=provider.send),
    ):
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
                base_url="http://offline",
                headers={"X-API-Key": settings.API_KEY},
                trust_env=False,
            ) as client,
        ):
            backend = "sqlite" if isinstance(database, Path) else "postgresql"
            require(get_engine().dialect.name == backend, "Unexpected storage backend")
            yield client
