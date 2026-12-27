"""Exercise the opt-in verifier in isolated processes, with the SDK HTTP boundary stubbed."""

import os
import subprocess
import sys

import pytest


# The subprocess loads settings only after installing this transport. No external HTTP.
_SCRIPT = """
import json
import runpy
import sys
from urllib.parse import parse_qs, urlsplit
import httpx
import requests

scenario = sys.argv[1]
calls = []
saved = {}

def send(session, request, **kwargs):
    url = urlsplit(request.url)
    calls.append((request.method, url.path))
    assert url.netloc == 'api.razorpay.com'
    assert kwargs['timeout'] == (3, 10)
    if request.method == 'POST':
        assert len(calls) == 1 and url.path == '/v1/orders'
        if scenario == 'exception':
            raise RuntimeError('private_failure_data')
        saved.update(json.loads(request.body), id='order_private', entity='order',
                     amount_paid=0, amount_due=19900, status='created')
        assert saved['amount'] == 19900 and saved['currency'] == 'INR'
        assert saved['notes']['acit_attempt']
        if scenario == 'paid':
            saved.update(status='paid', amount_paid=19900)
        return httpx.Response(200, json=saved)
    assert request.method == 'GET'
    if url.path == '/v1/orders':
        assert parse_qs(url.query)['receipt'] == [saved['receipt']]
        return httpx.Response(200, json={'entity':'collection', 'count':1, 'items':[saved]})
    assert url.path == '/v1/orders/order_private'
    if scenario == 'paid_on_read':
        saved.update(status='paid', amount_paid=19900, amount_due=0)
    if scenario == 'changed':
        saved.update(amount=1)
    return httpx.Response(200, json=saved)

requests.Session.send = send
try:
    runpy.run_module('src.sandbox', run_name='__main__')
finally:
    print('OUTBOUND', [c[0] for c in calls])
"""


def run_check(scenario: str, key: str, secret: str):
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT, scenario],
        env={
            **os.environ,
            "RAZORPAY_TEST_KEY_ID": key,
            "RAZORPAY_TEST_KEY_SECRET": secret,
            "RAZORPAY_KEY_ID": "rzp_live_must_never_be_used",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    for forbidden in (
        "private_failure_data",
        "sensitive_value",
        "order_private",
        "rzp_",
        "Bearer ",
    ):
        assert forbidden not in output
    return result.returncode, output


@pytest.mark.parametrize(
    "key,secret",
    [
        ("", ""),
        ("rzp_live_wrong", "sensitive_value"),
        ("rzp_test_synthetic", ""),
        ("rzp_test_offline", "sensitive_value"),
    ],
)
def test_missing_placeholder_or_live_credentials_never_reach_transport(key, secret):
    code, output = run_check("keys", key, secret)
    assert code != 0 and "OUTBOUND []" in output
    assert "Test credentials required" in output


def test_sandbox_checks_real_sdk_request_sequence_and_redacts_identifiers():
    code, output = run_check("success", "rzp_test_synthetic", "sensitive_value")
    assert code == 0, output
    assert "OUTBOUND ['POST', 'GET', 'GET']" in output
    assert "Sandbox verification passed" in output
    assert "payment pending" in output


@pytest.mark.parametrize("scenario", ["exception", "paid", "changed", "paid_on_read"])
def test_sandbox_fails_closed_without_a_second_post(scenario):
    code, output = run_check(scenario, "rzp_test_synthetic", "sensitive_value")
    assert code != 0
    assert "Sandbox verification passed" not in output
    assert output.count("'POST'") == 1
    assert "Traceback" not in output
