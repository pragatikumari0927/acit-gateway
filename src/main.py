"""ACIT Gateway — FastAPI application entry point."""

import hashlib
import hmac
import json
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from src.api.dependencies import (
    get_audit,
    get_catalog,
    get_engine,
    get_idempotency,
    get_vault,
    require_merchant,
)
from src.api.routes import audit as audit_routes
from src.api.routes import catalog as catalog_routes
from src.api.routes import checkout as checkout_routes
from src.api.routes import mandates as mandate_routes
from src.config import settings
from src.db.core import SchemaInitializer
from src.observability import (
    NO_AUTO_TELEMETRY,
    ObserveRequests,
    Operation,
    metrics,
    operation,
    tracing,
)
from src.services.audit import AuditLogger
from src.services.catalog import CatalogService
from src.services.idempotency import IdempotencyStore
from src.services.reconciliation import OrderReconciler
from src.services.vault import Vault
from src.services.webhook_apply import apply_verified_event, event_idempotency_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    engine = get_engine()
    reconciler = OrderReconciler()
    app.state.reconciler = reconciler
    try:
        await SchemaInitializer(engine).ensure()
        get_catalog()
        async with tracing(app):
            yield
    finally:
        await reconciler.drain()
        get_vault.cache_clear()
        get_audit.cache_clear()
        get_idempotency.cache_clear()
        await engine.dispose()
        get_engine.cache_clear()


# --- Razorpay Webhook Verification (native HMAC-SHA256) ---


def verify_razorpay_webhook_signature(body: str | bytes, signature: str, secret: str) -> bool:
    """Verify Razorpay webhook HMAC-SHA256 over the raw request body."""
    key = secret.encode("utf-8")
    msg = body if isinstance(body, bytes) else body.encode("utf-8")
    generated_signature = hmac.new(key=key, msg=msg, digestmod=hashlib.sha256).hexdigest()
    return hmac.compare_digest(generated_signature.encode(), signature.encode())


# --- MCP Models ---


class MCPRequest(BaseModel):
    """MCP JSON-RPC request."""

    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str
    params: dict[str, Any] | None = None


class MCPResponse(BaseModel):
    """MCP JSON-RPC response."""

    jsonrpc: str = "2.0"
    id: int | str | None = None


class MCPResult(MCPResponse):
    """Successful Catalog reply."""

    result: dict[str, Any]


class MCPError(MCPResponse):
    """Failed Catalog reply."""

    error: dict[str, Any]


# --- MCP Tools ---


class ListCatalogItemsArgs(BaseModel):
    """Arguments accepted by the `list_catalog_items` MCP tool."""

    merchant_id: str = Field(min_length=1)


def mcp_list_catalog_items(catalog: CatalogService, merchant_id: str) -> list[dict[str, Any]]:
    """Return a merchant's Catalog items. Raises KeyError for an unknown merchant."""
    return [item.model_dump() for item in catalog.get_catalog(merchant_id).items]


# --- MCP Router ---


def create_mcp_app() -> FastAPI:
    """Create MCP sub-application."""
    mcp_app = FastAPI(title="ACIT MCP Server", version="1.0.0", telemetry=NO_AUTO_TELEMETRY)

    @mcp_app.post("/", dependencies=[Depends(require_merchant)])
    async def mcp_endpoint(
        request: MCPRequest,
        catalog: CatalogService = Depends(get_catalog),
    ) -> MCPResult | MCPError:
        """Handle MCP JSON-RPC requests."""
        if request.method == "initialize":
            return MCPResult(
                id=request.id,
                result={
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "acit-gateway", "version": "1.0.0"},
                },
            )

        if request.method == "tools/list":
            return MCPResult(
                id=request.id,
                result={
                    "tools": [
                        {
                            "name": "list_catalog_items",
                            "description": "List available catalog items for a merchant",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "merchant_id": {
                                        "type": "string",
                                        "description": "Merchant whose Catalog to list",
                                    }
                                },
                                "required": ["merchant_id"],
                            },
                        }
                    ]
                },
            )

        if request.method == "tools/call":
            tool_name = request.params.get("name") if request.params else None
            args = request.params.get("arguments", {}) if request.params else {}

            if tool_name == "list_catalog_items":
                try:
                    tool_args = ListCatalogItemsArgs.model_validate(args)
                except ValidationError:
                    return MCPError(
                        id=request.id,
                        error={"code": -32602, "message": "merchant_id is required"},
                    )
                try:
                    items = mcp_list_catalog_items(catalog, tool_args.merchant_id)
                except KeyError:
                    return MCPError(
                        id=request.id,
                        error={"code": -32602, "message": "merchant_not_found"},
                    )
                return MCPResult(
                    id=request.id,
                    result={"content": [{"type": "text", "text": json.dumps(items)}]},
                )

            return MCPError(
                id=request.id,
                error={"code": -32601, "message": f"Unknown tool: {tool_name}"},
            )

        return MCPError(
            id=request.id,
            error={"code": -32601, "message": f"Method not found: {request.method}"},
        )

    @mcp_app.get("/")
    async def mcp_info():
        """MCP server info endpoint."""
        return {
            "name": "acit-gateway",
            "version": "1.0.0",
            "protocol": "MCP 2024-11-05",
            "transport": "HTTP",
        }

    return mcp_app


app = FastAPI(
    title="ACIT Gateway",
    description="Test-mode agentic payment bridge for Razorpay Buildathon",
    version="1.0.0",
    lifespan=lifespan,
    telemetry=NO_AUTO_TELEMETRY,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


app.get("/metrics", include_in_schema=False)(metrics)


@app.exception_handler(PoolTimeout)
@app.exception_handler(DBAPIError)
async def storage_error(request: Request, exc: DBAPIError | PoolTimeout) -> JSONResponse:
    """Report transient storage failures without implying that dispatch is safe to repeat."""
    if isinstance(exc, DBAPIError):
        # Keep programming errors visible. Extended SQLite codes carry the primary
        # code in the low byte. PostgreSQL uses SQLSTATE even through asyncpg.
        code = getattr(exc.orig, "sqlite_errorcode", None)
        state = getattr(exc.orig, "sqlstate", None)
        transient = code is not None and (code & 0xFF) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
            sqlite3.SQLITE_FULL,
        )
        if (
            not transient
            and state not in {"55P03", "40P01", "40001", "53100"}
            and not exc.connection_invalidated
        ):
            raise exc
    return JSONResponse({"detail": "storage_unavailable"}, status_code=503)


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy", "service": "acit-gateway"}


@app.get("/")
async def root():
    """Root endpoint."""
    return {
        "service": "ACIT Gateway",
        "description": "Test-mode agentic payment bridge",
        "version": "1.0.0",
        "docs": "/docs",
    }


# --- Webhook Handler ---


@app.post("/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(None, alias="X-Razorpay-Signature"),
    store: IdempotencyStore = Depends(get_idempotency),
    vault: Vault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit),
) -> Response:
    """Verify HMAC, claim the event, apply Mandate + Audit, keep the claim only on success."""
    body = await request.body()

    if not x_razorpay_signature:
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header")

    try:
        if not verify_razorpay_webhook_signature(
            body=body,
            signature=x_razorpay_signature,
            secret=settings.RAZORPAY_WEBHOOK_SECRET,
        ):
            raise ValueError("Signature mismatch")
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:
        # Invalid UTF-8, malformed JSON and integers over Python's digit limit.
        return Response(
            content='{"status": "error", "reason": "malformed_json"}',
            media_type="application/json",
        )
    if not isinstance(payload, dict):
        return Response(
            content='{"status": "error", "reason": "malformed_json"}',
            media_type="application/json",
        )

    provider_id = request.headers.get("X-Razorpay-Event-Id")
    event_id = f"razorpay:{provider_id}" if provider_id else event_idempotency_key(payload)
    with operation(request, Operation.WEBHOOK) as finish:
        result = await apply_verified_event(
            store=store,
            vault=vault,
            audit=audit,
            payload=payload,
            event_id=event_id,
        )
        finish(result["status"])
    return Response(
        content=json.dumps(result),
        media_type="application/json",
        status_code=503 if result["status"] == "retry" else 200,
    )


app.include_router(catalog_routes.router, prefix="/v1")
app.include_router(mandate_routes.router, prefix="/v1")
app.include_router(checkout_routes.router, prefix="/v1")
app.include_router(audit_routes.router, prefix="/v1")


# FastAPI lists independent dependencies as alternatives. Both credentials are
# required for the same request, so describe them in one OpenAPI requirement.
for path in ("/v1/envelopes", "/v1/checkout/execute"):
    app.openapi()["paths"][path]["post"]["security"] = [{"MerchantApiKey": [], "HTTPBearer": []}]


# Mount MCP if enabled
if settings.MCP_ENABLED:
    mcp_app = create_mcp_app()
    app.mount("/mcp", mcp_app)


# Included APIRouters retain their original relative paths in scope["route"].
# Resolve the complete templates once, without inspecting request URLs.
app.add_middleware(
    ObserveRequests,
    routes={id(r.original_route): r.path for r in iter_route_contexts(app.routes) if r.path},
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "src.main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        access_log=False,
        log_level=settings.LOG_LEVEL.lower(),
    )
