"""Operator upgrades run independently of the HTTP service and provider settings."""

import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from src.db.core import make_engine
from src.services.vault import Vault


def migrate(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "src.migrate", *args],
        env={"DATABASE_URL": url, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.asyncio
async def test_upgrade_legacy_file_twice_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE checkout_orders (mandate_id TEXT PRIMARY KEY, "
            "amount_paise INTEGER NOT NULL, order_id TEXT UNIQUE)"
        )
        db.execute("INSERT INTO checkout_orders VALUES ('m', 3000000000, NULL)")

    for _ in range(2):
        result = migrate(f"sqlite:///{path}")
        assert result.returncode == 0, result.stderr
        assert "revision 2" in result.stdout
    vault = Vault(path)
    try:
        saved = await vault.get_reservation("m")
        assert saved and saved.amount_paise == 3000000000 and saved.attempt_id is None
        with sqlite3.connect(path) as db:
            db.execute("UPDATE acit_schema SET revision=99")
        with pytest.raises(ValueError, match="revision"):
            await Vault(path, engine=vault.engine).has_agent("a")
        assert migrate(f"sqlite:///{path}").returncode != 0
    finally:
        await vault.engine.dispose()


def test_incompatible_legacy_schema_is_not_stamped(tmp_path: Path) -> None:
    path = tmp_path / "other.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE agents (unrelated TEXT)")
    result = migrate(f"sqlite:///{path}")
    assert result.returncode != 0 and "schema" in result.stderr
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [
            ("agents",)
        ]


def test_unknown_urls_fail_before_creating_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        make_engine("postgresl://test:private@localhost/gateway")
    assert not os.listdir(tmp_path)
    result = migrate("postgresl://test:private@localhost/gateway")
    assert result.returncode != 0 and "private" not in result.stderr


def test_comparison_never_falls_back_to_operator_url(tmp_path: Path) -> None:
    operator = tmp_path / "operator.db"
    result = subprocess.run(
        [sys.executable, "-m", "src.benchmark", "--compare-postgres"],
        env={"DATABASE_URL": f"sqlite:///{operator}", "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0 and "ACIT_TEST_POSTGRES_URL" in result.stderr
    assert not operator.exists() and not result.stdout
