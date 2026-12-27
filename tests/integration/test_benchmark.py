"""Exercise the public benchmark CLI in a clean process, including its error exits."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = """
import runpy
import sys

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("unexpected network access")

sys.addaudithook(offline)
runpy.run_module("src.benchmark", run_name="__main__")
"""


def run_cli(folder: Path, *args: str, script: str = _SCRIPT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        env={
            **os.environ,
            "RAZORPAY_KEY_ID": "rzp_live_operator",
            "RAZORPAY_KEY_SECRET": "operator_secret",
            "RAZORPAY_WEBHOOK_SECRET": "operator_webhook",
            "API_KEY": "operator_merchant",
            "AUDIT_ADMIN_API_KEY": "operator_admin",
            "DATABASE_URL": f"sqlite:///{folder / 'operator.db'}",
            "CHAOS_FAILURE_RATE": "operator_invalid",
        },
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_offline_benchmark_reports_validated_samples_and_stress(tmp_path: Path) -> None:
    result = run_cli(
        tmp_path, "--requests", "21", "--concurrency", "1", "4", "--burst", "16", "--json"
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
    for marker in ("operator_", "Bearer ", "PRIVATE KEY", "rzp_", "acit_attempt", "X-API-Key"):
        assert marker not in result.stdout + result.stderr
    data = json.loads(result.stdout)
    assert data["schema_version"] == 1
    assert data["environment"]["transport"] == "in-process ASGI"
    assert data["environment"]["provider"] == "simulated"
    assert [profile["concurrency"] for profile in data["profiles"]] == [1, 4]
    for profile in data["profiles"]:
        assert profile["chain_ok"] is True
        assert profile["provider_posts"] == 22  # Includes the warm-up.
        assert profile["audit_events"] == 66
        assert set(profile["metrics"]) == {"checkout", "over_limit", "capture"}
        for metric in profile["metrics"].values():
            samples = sorted(metric["samples_ns"])
            assert len(samples) == 21 and min(samples) > 0
            assert metric["peak_in_flight"] == profile["concurrency"]
            assert max(samples) <= metric["elapsed_ns"]
            assert metric["rps"] == round(21e9 / metric["elapsed_ns"], 3)
            for p in (50, 95, 99):
                sample = samples[math.ceil(len(samples) * p / 100) - 1]
                assert metric[f"p{p}_ms"] == round(sample / 1e6, 3)
    stress = data["stress"]
    assert stress["burst_size"] == 16
    assert stress["chain_ok"] and stress["audit_events"] == 35
    for name, outcome in (("normal", "allowed"), ("lost_reply", "executor_failure")):
        case = stress[name]
        assert case["checkout"] == {outcome: 1, "order_already_requested": 15}
        assert case["provider_posts"] == 1
        assert case["peak_in_flight"]["checkout"] == case["peak_in_flight"]["capture"] == 16
        assert case["capture"] == {"applied": 1, "already_processed": 15}
        assert case["payment_status"] == "captured"
    assert stress["normal"]["provider_gets"] == 0
    assert 2 <= stress["lost_reply"]["provider_gets"] <= 32
    assert stress["lost_reply"]["peak_in_flight"]["recovery"] == 16
    assert stress["lost_reply"]["early_event"] == "order_pending"
    assert stress["lost_reply"]["recovery"] == {"reconciled": 1, "already_recorded": 15}


@pytest.mark.parametrize(
    "args",
    [
        ["--requests", "0"],
        ["--requests", "1001"],
        ["--concurrency", "0"],
        ["--concurrency", "8", "8"],
        ["--requests", "2", "--concurrency", "3"],
        ["--concurrency", "65"],
        ["--burst", "1"],
        ["--burst", "65"],
    ],
)
def test_bounds_reject_invalid_runs_before_startup(tmp_path: Path, args: list[str]) -> None:
    result = run_cli(tmp_path, *args)
    assert result.returncode == 2
    assert "usage:" in result.stderr and not result.stdout


def test_benchmark_rejects_an_unexpected_success(tmp_path: Path) -> None:
    # A 200 response alone cannot satisfy the expected over_limit Refusal.
    script = _SCRIPT.replace(
        "runpy.run_module",
        """
import httpx
original = httpx.AsyncClient.post
async def altered(self, url, **kwargs):
    response = await original(self, url, **kwargs)
    if url == "/v1/envelopes" and response.json().get("reason_code") == "over_limit":
        mid = response.json()["mandate_id"]
        amount = kwargs["json"]["proposal"]["quoted_total_paise"]
        payment = {"id": "order_" + mid, "amount": amount, "currency": "INR"}
        data = {"mandate_id": mid, "allowed": True, "reason_code": None, "payment": payment}
        return httpx.Response(200, json=data, request=response.request)
    return response
httpx.AsyncClient.post = altered
runpy.run_module""",
    )
    result = run_cli(tmp_path, "--requests", "2", "--concurrency", "1", "--json", script=script)
    assert result.returncode != 0 and not result.stdout
    assert "over_limit" in result.stderr


def test_benchmark_rejects_crossed_payment_ids(tmp_path: Path) -> None:
    script = _SCRIPT.replace(
        "runpy.run_module",
        """
import httpx
original = httpx.AsyncClient.get
async def altered(self, url, **kwargs):
    response = await original(self, url, **kwargs)
    if url == "/v1/mandates/bench-1":
        data = response.json() | {"last_payment_id": "pay_order_bench-2_captured"}
        return httpx.Response(200, json=data, request=response.request)
    return response
httpx.AsyncClient.get = altered
runpy.run_module""",
    )
    result = run_cli(
        tmp_path, "--requests", "2", "--concurrency", "2", "--burst", "2", "--json", script=script
    )
    assert result.returncode != 0 and not result.stdout
    assert "misattributed" in result.stderr
