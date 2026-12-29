"""Exercise the operator CLI and the network-free disaster recovery drill."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlmodel import SQLModel

from src.backup import create, restore, verify
from src.services.audit import AuditLogger


def cli(*args: str | Path, ok: bool = True, module: str = "src.backup") -> dict:
    """Invoke the public CLI without any operator settings or network access."""
    script = """
import runpy,sys
def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError("network access")
sys.addaudithook(offline)
runpy.run_module(sys.argv.pop(1), run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, module, *args],
        env={
            "PATH": os.environ["PATH"],
            "PYTHON_DOTENV_DISABLED": "1",
            **{k: v for k, v in os.environ.items() if k.startswith("COV_CORE_")},
        },
        text=True,
        capture_output=True,
        timeout=45,
    )
    assert "private-marker" not in result.stdout + result.stderr
    if not ok:
        assert result.returncode != 0 and result.stderr and not result.stdout
        assert "Traceback" not in result.stderr
        return {}
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "live #1.db"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    return path


def test_live_wal_snapshot_and_repeated_scheduled_runs(database: Path, tmp_path: Path) -> None:
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO denylist VALUES ('committed', 'before')")
        db.commit()
        db.execute("INSERT INTO denylist VALUES ('private-marker', 'later')")
        first = cli("create", database, tmp_path)
        db.commit()
        second = cli("create", database, tmp_path)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    assert first["file"] != second["file"]
    for receipt, count in ((first, 1), (second, 2)):
        snapshot = tmp_path / receipt["file"]
        assert receipt["sha256"] == hashlib.sha256(snapshot.read_bytes()).hexdigest()
        assert receipt["audit_events"] == 0
        args = ("--sha256", receipt["sha256"])
        assert cli("verify", snapshot, *args)["sha256"] == receipt["sha256"]
        restored = tmp_path / f"restored {count}.db"
        assert cli("restore", snapshot, restored, *args)["audit_events"] == 0
        assert restored.read_bytes() == snapshot.read_bytes()
        if os.name == "posix":
            assert snapshot.stat().st_mode & 0o077 == restored.stat().st_mode & 0o077 == 0
        with closing(sqlite3.connect(restored)) as copy:
            assert copy.execute("SELECT count(*) FROM denylist").fetchone() == (count,)
            assert copy.execute(
                "SELECT agent_id FROM denylist WHERE added_at='before'"
            ).fetchone() == ("committed",)


def test_cli_rejects_missing_source_and_receipt_mismatch(database: Path, tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    cli("create", missing, tmp_path, ok=False)
    assert not missing.exists()
    receipt = cli("create", database, tmp_path)
    snapshot = tmp_path / receipt["file"]
    cli("restore", snapshot, missing, ok=False)
    cli("verify", snapshot, "--sha256", "0" * 64, ok=False)
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute("INSERT INTO denylist VALUES ('private-marker', 'after')")
        db.commit()
    cli("restore", snapshot, missing, "--sha256", receipt["sha256"], ok=False)
    assert not missing.exists()


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE checkout_attempts",
        "DROP TABLE checkout_orders; CREATE TABLE checkout_orders "
        "(mandate_id TEXT PRIMARY KEY, amount_paise INTEGER, order_id TEXT)",
        "DROP TABLE checkout_attempts; CREATE TABLE checkout_attempts "
        "(mandate_id TEXT PRIMARY KEY, attempt_id TEXT)",
        "ALTER TABLE mandates RENAME COLUMN revoked TO broken",
        "INSERT INTO checkout_attempts VALUES ('missing', 'orphan')",
        "UPDATE audit SET action=CAST(action AS BLOB)",
        "UPDATE audit SET action='private-marker'",
    ],
)
@pytest.mark.asyncio
async def test_invalid_data_never_becomes_a_snapshot_or_restore(
    database: Path, tmp_path: Path, statement: str
) -> None:
    audit = AuditLogger(database)
    try:
        await audit.log_entry({"action": "checkout.execute", "outcome": "refusal"})
    finally:
        await audit.engine.dispose()
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA foreign_keys=OFF")
        db.executescript(statement)
        db.commit()
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        create(database, tmp_path)
    with pytest.raises(ValueError):
        restore(database, tmp_path / "out.db", digest)
    assert list(tmp_path.iterdir()) == [database]
    assert hashlib.sha256(database.read_bytes()).hexdigest() == digest


def test_refuse_overwrite_and_sqlite_sidecars(database: Path, tmp_path: Path) -> None:
    receipt = create(database, tmp_path)
    snapshot = tmp_path / receipt.file
    target = tmp_path / "destination.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        occupied = Path(str(target) + suffix)
        occupied.write_bytes(b"keep")
        with pytest.raises(FileExistsError):
            restore(snapshot, target, receipt.sha256)
        assert occupied.read_bytes() == b"keep"
        occupied.unlink()
    assert not target.exists()
    if os.name == "posix":
        target.symlink_to(tmp_path / "missing.db")
        with pytest.raises(FileExistsError):
            restore(snapshot, target, receipt.sha256)
        assert target.is_symlink()
        target.unlink()
    Path(str(snapshot) + "-wal").touch()
    with pytest.raises(ValueError):
        restore(snapshot, target, receipt.sha256)
    assert not target.exists()


def test_disaster_recovery_drill() -> None:
    result = cli(module="src.recovery_drill")
    assert result["provider_posts"] == result["provider_gets"] == 2
    assert result["snapshot_events"] == 3
    assert result["final_events"] == 6
    assert result["chain_ok"] and result["corruption_rejected"]
    assert result["snapshot_bytes"] > 0
    assert 0 < result["restore_ms"] < result["recovery_ms"]
    assert result["backup_ms"] > 0


def test_non_database_and_truncated_file_are_refused(database: Path, tmp_path: Path) -> None:
    receipt = create(database, tmp_path)
    snapshot = tmp_path / receipt.file
    assert verify(snapshot, receipt.sha256) == receipt
    for invalid in (b"private-marker", snapshot.read_bytes()[:512]):
        snapshot.write_bytes(invalid)
        digest = hashlib.sha256(invalid).hexdigest()
        with pytest.raises(sqlite3.DatabaseError):
            restore(snapshot, tmp_path / "bad.db", digest)
        assert not (tmp_path / "bad.db").exists()


def test_two_restores_cannot_replace_each_other(database: Path, tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    first = create(database, tmp_path)
    with closing(sqlite3.connect(database)) as db:
        db.execute("INSERT INTO denylist VALUES ('later', 'after')")
        db.commit()
    second = create(database, tmp_path)
    assert first.sha256 != second.sha256
    target = tmp_path / "fresh.db"
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [
            pool.submit(restore, tmp_path / r.file, target, r.sha256) for r in (first, second)
        ]
    winners = [job.result() for job in attempts if job.exception() is None]
    assert len(winners) == 1
    assert sum(isinstance(job.exception(), FileExistsError) for job in attempts) == 1
    assert verify(target, winners[0].sha256) == winners[0]


@pytest.mark.parametrize("name", ["other.db-wal", "restored?test.db", ":memory:"])
def test_restore_requires_an_unambiguous_gateway_path(
    database: Path, tmp_path: Path, name: str
) -> None:
    receipt = create(database, tmp_path)
    with pytest.raises(ValueError):
        restore(tmp_path / receipt.file, tmp_path / name, receipt.sha256)
    assert not (tmp_path / name).exists()


def test_postgres_tools_require_explicit_database(tmp_path: Path) -> None:
    cli("create-postgres", tmp_path, ok=False)
    cli("--postgres", module="src.recovery_drill", ok=False)
    assert not list(tmp_path.iterdir())


def test_postgres_drill_does_not_print_the_database_url() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "src.recovery_drill", "--postgres"],
        env={"ACIT_TEST_POSTGRES_URL": "postgresql://role:private-marker@localhost:bad-port/test"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0 and not result.stdout
    assert "Traceback" not in result.stderr and "private-marker" not in result.stderr
