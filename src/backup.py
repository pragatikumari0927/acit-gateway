"""Back up SQLite or PostgreSQL, verify a sealed snapshot or restore a fresh SQLite file."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from pydantic import BaseModel
from sqlalchemy import Connection, create_engine
from sqlalchemy.engine import URL
from sqlmodel import SQLModel

from src.db import schema
from src.db.core import make_engine
from src.db.models import AuditRow
from src.db.transfer import copy_tables
from src.services.audit import verify_audit_rows

_SIDECARS = ("-wal", "-shm", "-journal")


class Receipt(BaseModel):
    """Record the SHA-256 separately from the snapshot for a future restore."""

    file: str
    sha256: str
    size_bytes: int
    audit_events: int


def _has_sidecars(path: Path) -> bool:
    return any(os.path.lexists(str(path) + suffix) for suffix in _SIDECARS)


def _check_snapshot(path: Path) -> None:
    if not path.is_file() or path.is_symlink() or _has_sidecars(path):
        raise ValueError("Expected a standalone snapshot")


def _validate(db: sqlite3.Connection) -> int:
    """Inspect the copy directly. Starting the Gateway could recreate missing tables."""
    db.execute("PRAGMA trusted_schema=OFF")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign key check failed")

    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    for table in SQLModel.metadata.sorted_tables:
        fields = dict(db.execute("SELECT name, pk FROM pragma_table_info(?)", (table.name,)))
        keys = {name for name, pk in fields.items() if pk}
        if (
            table.name not in tables
            or not set(table.columns.keys()) <= fields.keys()
            or keys != set(table.primary_key.columns.keys())
        ):
            raise ValueError("Incompatible Gateway schema")

    indexes = db.execute("PRAGMA index_list(checkout_orders)")
    unique_order_id = any(
        db.execute("SELECT name FROM pragma_index_info(?)", (name,)).fetchall() == [("order_id",)]
        for _, name, unique, _, partial in indexes
        if unique and not partial
    )
    references = db.execute("PRAGMA foreign_key_list(checkout_attempts)")
    if not unique_order_id or not any(
        row[2:5] == ("checkout_orders", "mandate_id", "mandate_id") and row[6] == "CASCADE"
        for row in references
    ):
        raise ValueError("Missing reservation constraints")

    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT * FROM audit ORDER BY rowid")
    if not verify_audit_rows(AuditRow.model_validate(dict(row), strict=True) for row in rows):
        raise ValueError("Audit chain verification failed")
    return int(db.execute("SELECT count(*) FROM audit").fetchone()[0])


def _inspect(path: Path, expected: str | None = None) -> Receipt:
    _check_snapshot(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected is not None and digest != expected:
        raise ValueError("Snapshot digest mismatch")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        count = _validate(db)
    return Receipt(
        file=path.name, sha256=digest, size_bytes=path.stat().st_size, audit_events=count
    )


def verify(snapshot: Path, sha256: str) -> Receipt:
    """Check a sealed file against its separately retained receipt and the Gateway schema."""
    return _inspect(snapshot, sha256)


def _publish(staged: Path, target: Path, expected: str | None = None) -> Receipt:
    receipt = _inspect(staged, expected)
    if _has_sidecars(target):
        raise FileExistsError("Destination has SQLite sidecars")
    with staged.open("rb") as stream:
        os.fsync(stream.fileno())
    # A same-filesystem link publishes the complete file and cannot replace a racing writer.
    os.link(staged, target)
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return receipt.model_copy(update={"file": target.name})


def _progress(status: int, remaining: int, total: int) -> None:
    # Connection.backup retries BUSY and LOCKED indefinitely by default.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise sqlite3.OperationalError("Snapshot busy")


def create(source: Path, directory: Path) -> Receipt:
    """Take a consistent online backup including committed WAL pages."""
    if not source.is_file():
        raise FileNotFoundError("Source database missing")
    target = directory / datetime.now(UTC).strftime("acit-%Y%m%dT%H%M%S.%fZ.db")
    with TemporaryDirectory(dir=directory) as work:
        staged = Path(work) / "snapshot.db"
        staged.touch(mode=0o600)
        uri = source.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as live, closing(
            sqlite3.connect(staged)
        ) as out:
            # Pin the read view while the source continues to accept WAL writes.
            live.execute("BEGIN")
            live.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            live.backup(out, pages=256, progress=_progress)
            out.execute("PRAGMA journal_mode=DELETE").fetchone()
        return _publish(staged, target)


def _snapshot_postgres(source: Connection, staged: Path) -> None:
    # Pin a single view before reading the revision or any data. Refuse a
    # partial export when row-level security would silently omit records.
    source.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    source.exec_driver_sql("SET LOCAL row_security = off")
    schema.current(source)
    output = create_engine(URL.create("sqlite", database=str(staged)))
    try:
        with output.begin() as target:
            target.exec_driver_sql("PRAGMA foreign_keys=ON")
            schema.upgrade(target)
            copy_tables(source, target)
    finally:
        output.dispose()


async def create_postgres(url: str, directory: Path) -> Receipt:
    """Seal a portable snapshot of the Gateway tables from a live PostgreSQL database."""
    if not url.startswith(("postgresql://", "postgresql+asyncpg://")):
        raise ValueError("PostgreSQL source required")
    target = directory / datetime.now(UTC).strftime("acit-pg-%Y%m%dT%H%M%S.%fZ.db")
    with TemporaryDirectory(dir=directory) as work:
        staged = Path(work) / "snapshot.db"
        staged.touch(mode=0o600)
        engine = make_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(_snapshot_postgres, staged)
        finally:
            await engine.dispose()
        return _publish(staged, target)


def restore(snapshot: Path, target: Path, sha256: str) -> Receipt:
    """Verify the exact bytes to be installed, then publish only to a fresh path."""
    _check_snapshot(snapshot)
    # The Gateway builds a SQLite URL from this path. A query string changes its file.
    if (
        "?" in str(target.absolute())
        or target.name == ":memory:"
        or target.name.lower().endswith(_SIDECARS)
    ):
        raise ValueError("Reserved SQLite filename")
    if os.path.lexists(target) or _has_sidecars(target):
        raise FileExistsError("Destination in use")
    with TemporaryDirectory(dir=target.parent) as work:
        staged = Path(work) / "restore.db"
        staged.touch(mode=0o600)
        with snapshot.open("rb") as src, staged.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        return _publish(staged, target, sha256)


def main() -> None:
    """Run one operator action without loading Gateway settings."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("create", help="Write a timestamped file in an existing directory")
    backup.add_argument("source", type=Path)
    backup.add_argument("directory", type=Path)
    postgres = commands.add_parser(
        "create-postgres", help="Read the exported PostgreSQL DATABASE_URL"
    )
    postgres.add_argument("directory", type=Path)
    for name in ("verify", "restore"):
        command = commands.add_parser(name)
        command.add_argument("snapshot", type=Path)
        if name == "restore":
            command.add_argument("target", type=Path)
        command.add_argument("--sha256", required=True, help="Digest from the original receipt")
    args = parser.parse_args()
    start = perf_counter_ns()
    try:
        if args.command == "create":
            receipt = create(args.source, args.directory)
        elif args.command == "create-postgres":
            if not os.getenv("DATABASE_URL"):
                parser.error("Set DATABASE_URL to the PostgreSQL source")
            try:
                receipt = asyncio.run(create_postgres(os.environ["DATABASE_URL"], args.directory))
            except Exception as exc:
                # Driver errors may contain URLs, bound values or provider payloads.
                parser.exit(
                    1,
                    f"PostgreSQL snapshot failed ({type(exc).__name__}). Check storage, schema and Audit.\n",
                )
        elif args.command == "verify":
            receipt = verify(args.snapshot, args.sha256)
        else:
            receipt = restore(args.snapshot, args.target, args.sha256)
    except FileExistsError:
        parser.exit(1, "Destination already exists or has SQLite sidecars. Use a new path.\n")
    except (sqlite3.Error, ValueError, OSError):
        parser.exit(1, "Snapshot failed. Check paths, storage, receipt, schema and Audit chain.\n")
    elapsed = (perf_counter_ns() - start) / 1_000_000
    print(json.dumps({**receipt.model_dump(), "elapsed_ms": round(elapsed, 3)}))


if __name__ == "__main__":
    main()
