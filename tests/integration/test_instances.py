"""Black-box checks for independent Gateway processes sharing a PostgreSQL database."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_instances_require_dedicated_postgres(tmp_path: Path) -> None:
    operator = tmp_path / "operator.db"
    result = subprocess.run(
        [sys.executable, "-m", "src.instances"],
        env={"DATABASE_URL": f"sqlite:///{operator}", "PYTHON_DOTENV_DISABLED": "1"},
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode and "ACIT_TEST_POSTGRES_URL" in result.stderr
    assert not result.stdout and not operator.exists()


@pytest.mark.skipif(not os.getenv("ACIT_TEST_POSTGRES_URL"), reason="Needs test PostgreSQL")
def test_independent_instances_share_payment_authority(tmp_path: Path) -> None:
    operator = tmp_path / "operator.db"
    result = subprocess.run(
        [sys.executable, "-m", "src.instances", "--instances", "2", "--copies", "4"],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{operator}"},
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert os.environ["ACIT_TEST_POSTGRES_URL"] not in result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert not operator.exists()
    data = json.loads(result.stdout)
    assert data["instances"] == 2 and data["copies_per_instance"] == 4
    assert data["backend"] == "postgresql" and data["provider"] == "simulated"
    assert data["chain_ok"] and data["audit_events"] == 19
    assert data["blocked_instances"] == {
        "normal.checkout": 2,
        "normal.capture": 2,
        "lost_reply.checkout": 2,
        "lost_reply.reconcile": 2,
        "lost_reply.capture": 2,
    }
    for name, winner in [("normal", "allowed"), ("lost_reply", "executor_failure")]:
        case = data[name]
        assert case["checkout"] == {winner: 1, "order_already_requested": 7}
        assert case["capture"] == {"applied": 1, "already_processed": 7}
        assert case["provider_posts"] == 1 and case["payment_status"] == "captured"
        assert case["replay_after_restart"] == "already_processed"
    assert data["normal"]["provider_gets"] == 0
    assert data["lost_reply"]["provider_gets"] == 4
    assert data["lost_reply"]["early_event"] == "order_pending"
    assert data["lost_reply"]["reconcile"] == {"reconciled": 1, "already_recorded": 7}
