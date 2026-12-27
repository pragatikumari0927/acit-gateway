"""Explicit test-mode smoke check. Creates one unpaid Razorpay order in a fresh process."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx


async def verify() -> None:
    """Use the public HTTP flow, then read the same receipt and ID from the provider."""
    from src.api.dependencies import get_catalog, get_razorpay_client, get_vault
    from src.demo import checkout, require
    from src.main import app
    from src.services.executor import PaymentExecutor

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://sandbox",
            trust_env=False,
        ) as client,
    ):
        offer = get_catalog().get_catalog("m_test").items[0]
        require(offer.unit_amount_paise == 19900, "Unexpected Catalog amount")
        mandate_id, payment = await checkout(client, offline=False)
        reservation = await get_vault().get_reservation(mandate_id)
        if reservation is None or not reservation.attempt_id:
            raise RuntimeError("Missing reservation")
        # Use both GETs even though the saved ID makes local reconciliation a no-op.
        executor = PaymentExecutor(client=get_razorpay_client())
        fetched = await asyncio.to_thread(
            executor.fetch_verified_order, mandate_id, 19900, reservation.attempt_id
        )
        require(fetched["id"] == reservation.order_id == payment["id"], "Provider ID mismatch")
        for snapshot in (payment, fetched):
            require(
                snapshot.get("status") == "created"
                and snapshot.get("amount_paid") == 0
                and snapshot.get("amount_due") == 19900,
                "Unexpected provider payment state",
            )
        stored = await client.get(f"/v1/mandates/{mandate_id}")
        stored.raise_for_status()
        require(stored.json()["payment_status"] is None, "Unexpected local payment state")


def main() -> None:
    """Keep credentials, IDs, provider bodies and exceptions out of public logs."""
    key_id = os.environ.get("RAZORPAY_TEST_KEY_ID", "")
    secret = os.environ.get("RAZORPAY_TEST_KEY_SECRET", "")
    if (
        not re.fullmatch(r"rzp_test_[A-Za-z0-9]+", key_id)
        or key_id in {"rzp_test_offline", "rzp_test_key"}
        or not secret.strip()
    ):
        raise SystemExit("Test credentials required. Configure both Razorpay test secrets.")
    if "src.config" in sys.modules:
        raise SystemExit("Start the sandbox check in a fresh process.")
    with TemporaryDirectory() as directory:
        os.environ.update(
            RAZORPAY_KEY_ID=key_id,
            RAZORPAY_KEY_SECRET=secret,
            RAZORPAY_WEBHOOK_SECRET=secrets.token_hex(32),
            API_KEY=secrets.token_hex(32),
            AUDIT_ADMIN_API_KEY=secrets.token_hex(32),
            DATABASE_URL=f"sqlite:///{Path(directory) / 'sandbox.db'}",
            CHAOS_ENABLED="false",
            MCP_ENABLED="false",
        )
        try:
            # The interactive demo normally prints provider IDs for the operator.
            with redirect_stdout(None), redirect_stderr(None):
                asyncio.run(verify())
        except (Exception, SystemExit):
            raise SystemExit(
                "Sandbox verification failed. Check the test dashboard before retrying. "
                "An unpaid test order may already exist."
            ) from None
    print("Sandbox verification passed. One INR 199 test order, payment pending.")
    print("Receipt and provider ID verified. Replay refused. Audit chain verified.")


if __name__ == "__main__":
    main()
