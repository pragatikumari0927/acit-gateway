"""Run against the generated HTML in an offline Chrome profile, including CI's Docker build."""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright


def history(path: Path, entries: list[dict]) -> None:
    """Produce a small, consistent historical export for the import checks."""
    previous = "0" * 64
    for row in entries:
        row.pop("entry_hash")
        row["previous_hash"] = previous
        canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
        previous = hashlib.sha256((previous + canonical).encode()).hexdigest()
        row["entry_hash"] = previous
    path.write_text(json.dumps({"chain_ok": True, "entries": entries}), encoding="utf-8")


def check(path: Path) -> None:
    """Check the display, keyboard controls, export round trip and tamper detection."""
    errors: list[str] = []
    with sync_playwright() as playwright, TemporaryDirectory() as temp:
        browser = playwright.chromium.launch(
            executable_path=os.getenv("CHROME_BIN") or shutil.which("google-chrome")
        )
        page = browser.new_page(offline=True, viewport={"width": 1366, "height": 850})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda req: errors.append(req.url) if req.url != path.as_uri() else None)
        page.goto(path.as_uri())
        expect(page.get_by_role("button", name="Chain verified")).to_be_visible()
        expect(page.locator("#total")).to_have_text("₹597.00")
        expect(page.locator("#orders-count")).to_have_text("4")
        expect(page.locator("#refusals")).to_have_text("4")
        rows = page.locator("#rows button")
        expect(rows).to_have_count(6)
        detail = page.locator("#detail")
        expect(detail).to_contain_text("Order recovered")
        expect(detail).to_contain_text("Payment captured")
        detail.locator("summary").first.press("Enter")
        expect(detail.locator("pre").first).to_contain_text("executor_failure")
        search = page.get_by_role("searchbox")
        search.fill("over_limit")
        expect(rows).to_have_count(1)
        expect(detail).to_contain_text("Spending limit")
        search.fill("unknown-mandate")
        expect(rows).to_have_count(0)
        expect(detail).not_to_contain_text("Spending limit")
        search.fill("")
        page.get_by_role("combobox").select_option(label="Captured")
        expect(rows).to_have_count(2)
        rows.last.press("Enter")
        expect(detail).to_contain_text("Replay refused")
        expect(page.get_by_role("heading", name="Audit trail demo-1001")).to_be_focused()
        page.keyboard.press("Tab")
        expect(detail.locator("summary").first).to_be_focused()
        page.get_by_role("button", name="Back to mandates").click()
        expect(rows.last).to_be_focused()
        page.get_by_role("button", name="Chain verified").click()
        modal = page.get_by_role("dialog")
        expect(modal).to_contain_text("11")
        modal.get_by_role("button", name="Test a change").click()
        expect(modal).to_contain_text("Change detected")
        page.keyboard.press("Escape")
        with page.expect_download() as saved:
            page.get_by_role("button", name="Save JSON").click()
        exported = Path(temp) / "audit.json"
        saved.value.save_as(exported)
        upload = page.locator('input[type="file"]')
        snapshot = json.loads(exported.read_text(encoding="utf-8"))
        upload.set_input_files(exported)
        expect(page.get_by_text("Local export", exact=True)).to_be_visible()
        expect(rows).to_have_count(6)
        snapshot["entries"][1]["outcome"] = "changed"
        exported.write_text(json.dumps(snapshot), encoding="utf-8")
        upload.set_input_files(exported)
        expect(page.get_by_role("alert")).to_contain_text("event 2")
        expect(rows).to_have_count(0)
        # A later Refusal cannot change a captured payment. Missing legacy IDs
        # must not contribute to recorded orders or captured value.
        entries = snapshot["entries"]
        extra = entries[3] | {"mandate_id": "demo-1001", "agent_id": "₹ <img> 🚲"}
        legacy = entries[4] | {"metadata_json": None}
        history(exported, [entries[0], entries[2], extra, legacy])
        upload.set_input_files(exported)
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text("Review")
        expect(page.locator("#orders-count")).to_have_text("1")
        expect(rows.last).to_contain_text("Payment captured")
        expect(page.locator("#total")).to_have_text("₹398.00")
        rows.last.click()
        detail.locator("summary").last.click()
        expect(detail.locator("pre").last).to_contain_text("₹ <img> 🚲")
        expect(page.locator("img")).to_have_count(0)
        exported.write_text('{"chain_ok":true,"entries":[]}', encoding="utf-8")
        upload.set_input_files(exported)
        expect(page.get_by_role("alert")).to_contain_text("full audit export")
        expect(page.get_by_role("button", name="Save JSON")).to_be_disabled()
        page.get_by_role("button", name="Load demo").click()
        expect(rows).to_have_count(6)
        for width in (320, 390, 768, 1024, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            rows.first.click()
            detail.locator("summary").first.click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert not errors, errors
        browser.close()
    print("Offline dashboard passed in Chrome")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
