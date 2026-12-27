"""Isolate tests from operator credentials and any real local database."""

from __future__ import annotations

import os

os.environ.update(
    RAZORPAY_KEY_ID="rzp_test_key",
    RAZORPAY_KEY_SECRET="rzp_test_secret",
    RAZORPAY_WEBHOOK_SECRET="test_webhook_secret",
    API_KEY="test_api_key",
    AUDIT_ADMIN_API_KEY="test_audit_admin_api_key",
    DATABASE_URL="sqlite:///:memory:",
    METRICS_TOKEN="",
    OTLP_TRACES_ENDPOINT="",
    MCP_ENABLED="false",
    CHAOS_ENABLED="false",
)
