"""Upgrade DATABASE_URL or import a verified SQLite backup into empty PostgreSQL storage."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import Connection, create_engine, func, literal_column, select
from sqlalchemy.engine import URL
from sqlmodel import SQLModel

from src.backup import restore
from src.db import schema
from src.db.core import make_engine
from src.db.models import AuditRow
from src.services.audit import verify_audit_rows


def _copy(target: Connection, snapshot: Path) -> None:
    # Take all locks before checking emptiness. Abort on concurrent access,
    # even if the first table happens to be empty. Names are fixed in code.
    tables = SQLModel.metadata.sorted_tables
    target.exec_driver_sql(
        "LOCK TABLE " + ", ".join(t.name for t in tables) + " IN ACCESS EXCLUSIVE MODE NOWAIT"
    )
    if any(target.execute(select(t).limit(1)).first() for t in tables):
        raise ValueError("Import requires empty Gateway tables")

    source = create_engine(URL.create("sqlite", database=str(snapshot)))
    try:
        with source.connect() as db:
            db.exec_driver_sql("PRAGMA trusted_schema=OFF")
            db.exec_driver_sql("PRAGMA query_only=ON")
            schema.current(db)  # Also accept verified, unversioned SQLite backups.
            for table in tables:
                read = select(table)
                if table.name == "audit":
                    read = read.order_by(literal_column("rowid"))
                count = 0
                for batch in db.execute(read).mappings().partitions(500):
                    target.execute(table.insert(), [dict(row) for row in batch])
                    count += len(batch)
                if count != target.scalar(select(func.count()).select_from(table)):
                    raise ValueError("Incomplete migration")
    finally:
        source.dispose()

    audit = select(AuditRow).order_by(literal_column("rowid")).execution_options(yield_per=500)
    rows = target.execute(audit).mappings()
    if not verify_audit_rows(AuditRow.model_validate(dict(row), strict=True) for row in rows):
        raise ValueError("Imported Audit chain failed verification")


async def migrate(url: str, snapshot: Path | None = None, sha256: str | None = None) -> None:
    """Apply pending revisions and any requested data transfer as one atomic operation."""
    if (snapshot is None) != (sha256 is None):
        raise ValueError("Supply both --from-sqlite and --sha256")
    if snapshot and not url.startswith(("postgresql://", "postgresql+asyncpg://")):
        raise ValueError("SQLite import requires a PostgreSQL destination")
    engine = make_engine(url)
    try:
        with TemporaryDirectory() as work:
            staged = Path(work) / "source.db"
            if snapshot is not None and sha256 is not None:
                # Read only the private copy whose exact bytes passed verification.
                restore(snapshot, staged, sha256)
            async with engine.begin() as conn:
                await conn.run_sync(schema.upgrade)
                if snapshot is not None:
                    await conn.run_sync(_copy, staged)
    finally:
        await engine.dispose()


def main() -> None:
    """Run without reading provider settings or printing the connection URL."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-sqlite", type=Path, help="Sealed file from src.backup create")
    parser.add_argument("--sha256", help="Separately retained snapshot digest")
    args = parser.parse_args()
    if not os.getenv("DATABASE_URL"):
        parser.error("Set DATABASE_URL explicitly")
    try:
        asyncio.run(migrate(os.environ["DATABASE_URL"], args.from_sqlite, args.sha256))
    except Exception as error:
        raise SystemExit(
            f"Gateway schema migration failed ({type(error).__name__}). "
            "Check the target schema, access and snapshot receipt."
        ) from None
    print(f"Gateway schema at revision {schema.REVISION}")


if __name__ == "__main__":
    main()
