"""Smoke the actual Compose stack, including PromQL, the browser and a correlated trace."""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

GRAFANA = "http://127.0.0.1:3000"
JAEGER = "http://127.0.0.1:16686"


def read(url):
    with urlopen(url, timeout=4) as response:
        return json.load(response)


def query(expr):
    url = GRAFANA + "/api/datasources/proxy/uid/acit-prometheus/api/v1/query?"
    result = read(url + urlencode({"query": expr}))["data"]["result"]
    values = [float(row["value"][1]) for row in result]
    assert values and all(math.isfinite(v) and v > 0 for v in values), expr
    return result


def check_data(logs):
    assert read(GRAFANA + "/api/health")["database"] == "ok"
    provisioned = read(GRAFANA + "/api/dashboards/uid/acit-gateway")
    assert not provisioned["meta"]["canEdit"]
    panels = provisioned["dashboard"]["panels"]
    assert len(panels) == 8
    query('up{job="acit"}')
    for panel in panels:
        for target in panel["targets"]:
            query(target["expr"])

    # Match a particular allowed order from the actual JSON log, including its child span.
    records = [json.loads(line) for line in logs().splitlines() if line.startswith("{")]
    blocked = {r["trace_id"] for r in records if r.get("reason_code") == "idpi_detected"}
    assert any(r.get("outcome") == "idpi_detected" and r["trace_id"] in blocked for r in records)
    allowed = [r for r in records if r.get("outcome") == "allowed"]
    assert len(allowed) >= 3
    request = allowed[-3]
    trace_id = request["trace_id"]
    trace = read(f"{JAEGER}/api/v3/traces/{trace_id}")["result"]
    spans = {
        span["name"]: span
        for resource in trace["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    }
    server, child = spans["POST /v1/envelopes"], spans["acit.checkout"]
    assert server["traceId"] == child["traceId"] == trace_id
    assert child["parentSpanId"] == server["spanId"]
    attrs = {a["key"]: a["value"].get("stringValue") for a in server["attributes"]}
    assert attrs["acit.request_id"] == request["request_id"] and attrs["acit.outcome"] == "allowed"
    assert "demo-100" not in json.dumps([records, trace])
    print("Verified all eight panels, Prometheus scrapes and a log-linked checkout trace.")


def check(logs, output):
    deadline = time.monotonic() + 150
    while True:
        try:
            check_data(logs)
            break
        except (OSError, KeyError, AssertionError, json.JSONDecodeError):
            if time.monotonic() > deadline:
                raise
            time.sleep(3)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.getenv("CHROME_BIN") or shutil.which("google-chrome")
        )
        page = browser.new_page(locale="en-US", viewport={"width": 1480, "height": 900})
        page.goto(GRAFANA)
        for label in ("Orders recovered", "Over limit", "Applied", "HTTP 503", "Reconciliation"):
            expect(page.get_by_text(label, exact=True).first).to_be_visible(timeout=30000)
        expect(page.get_by_text("No data", exact=True)).to_have_count(0)
        page.screenshot(path=output, full_page=True)
        with page.expect_popup() as popup:
            page.get_by_text("Explore traces", exact=True).click()
        traces = popup.value
        expect(traces).to_have_url(re.compile(r"^" + re.escape(JAEGER) + "/search"), timeout=15000)
        expect(traces.locator("body")).to_contain_text("POST /v1/envelopes", timeout=30000)
        browser.close()
    print("Grafana rendered checkout, retry and latency data. Jaeger displayed the demo traces.")


def gateway_logs():
    return subprocess.check_output(
        ["docker", "compose", "logs", "--no-color", "--no-log-prefix", "gateway"], text=True
    )


if __name__ == "__main__":
    check(gateway_logs, Path(sys.argv[1]))
