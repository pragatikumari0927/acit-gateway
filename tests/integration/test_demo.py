"""Smoke test the same one-command demo a judge can run from a clean clone."""

import subprocess
import sys


def test_offline_demo() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "src.demo"], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    for step in (
        "idpi_detected",
        "over_limit",
        "order_demo",
        "already_processed",
        "captured",
        "Audit chain verified",
    ):
        assert step in result.stdout
    assert "Bearer " not in result.stdout
