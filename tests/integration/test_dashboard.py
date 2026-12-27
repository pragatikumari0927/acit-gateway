"""Exercise the exported dashboard with network access forbidden."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.db.models import AuditRow
from src.services.audit import AuditLogger


_NO_NETWORK = """
import runpy
import sys

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("No network access allowed")

sys.addaudithook(offline)
runpy.run_module("src.dashboard", run_name="__main__")
"""


def generate(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _NO_NETWORK, "--output", str(path)],
        env={
            **os.environ,
            "CHAOS_FAILURE_RATE": "operator_invalid",
            "LOG_LEVEL": "",
            "OTLP_TRACES_ENDPOINT": "operator_invalid",
            "METRICS_TOKEN": "operator_merchant",
            "RAZORPAY_KEY_ID": "rzp_live_operator",
            "RAZORPAY_KEY_SECRET": "operator_secret",
            "RAZORPAY_WEBHOOK_SECRET": "operator_webhook",
            "API_KEY": "operator_merchant",
            "AUDIT_ADMIN_API_KEY": "operator_admin",
            "DATABASE_URL": f"sqlite:///{path.parent / 'operator.db'}",
        },
        text=True,
        capture_output=True,
        timeout=30,
    )


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory: pytest.TempPathFactory) -> str:
    folder = tmp_path_factory.mktemp("dashboard")
    path = folder / "offline.html"
    result = generate(path)
    assert result.returncode == 0, result.stderr
    assert list(folder.iterdir()) == [path]
    html = path.read_text(encoding="utf-8")
    assert "operator_" not in html + result.stdout + result.stderr
    return html


def test_dashboard_is_portable_and_contains_no_credentials(snapshot: str) -> None:
    assert "connect-src 'none'" in snapshot
    assert not re.search(r"<(?:link|script|img)\b[^>]+(?:src|href)=", snapshot, re.I)
    for marker in ("Bearer ", "PRIVATE KEY", "rzp_", "acit_attempt", "X-API-Key"):
        assert marker not in snapshot


@pytest.mark.asyncio
async def test_dashboard_uses_a_verified_gateway_export(snapshot: str) -> None:
    match = re.search(
        r'<script id="snapshot" type="application/json">(.*?)</script>', snapshot, re.S
    )
    assert match
    export = json.loads(match[1])
    rows = [AuditRow.model_validate(row) for row in export["entries"]]
    assert export["chain_ok"] is True and await AuditLogger(":memory:").verify_chain(rows)
    assert len({row.mandate_id for row in rows}) == 6
    assert len(rows) == 11
    assert {
        json.loads(row.metadata_json)["reason_code"] for row in rows if row.outcome == "refusal"
    } == {
        "over_limit",
        "idpi_detected",
        "executor_failure",
        "order_already_requested",
    }
    recovered = [row for row in rows if row.action == "checkout.reconcile"]
    assert len(recovered) == 1
    history = [row for row in rows if row.mandate_id == recovered[0].mandate_id]
    assert [row.outcome for row in history] == ["refusal", "ok", "captured"]
    assert (
        json.loads(history[1].metadata_json)["order_id"]
        == json.loads(history[2].metadata_json)["order_id"]
    )
    assert [row.outcome for row in rows if row.action == "webhook.apply"].count("captured") == 2
    assert sum(row.outcome == "failed" for row in rows) == 1


def test_dashboard_does_not_overwrite_other_files(tmp_path: Path) -> None:
    path = tmp_path / "notes.html"
    path.write_text("keep", encoding="utf-8")
    assert generate(path).returncode != 0
    assert path.read_text(encoding="utf-8") == "keep"
