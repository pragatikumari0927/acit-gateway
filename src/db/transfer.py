"""Stream the Gateway's application tables between empty, versioned stores."""

from __future__ import annotations

from sqlalchemy import Connection, func, literal_column, select
from sqlmodel import SQLModel

from src.db.models import AuditRow


def copy_tables(source: Connection, target: Connection) -> None:
    """Copy parents before children and preserve the Audit sequence across row ID changes."""
    for table in SQLModel.metadata.sorted_tables:
        read = select(table)
        if table.name == AuditRow.__tablename__:
            read = read.order_by(literal_column("rowid"))
        count = 0
        with source.execute(read.execution_options(yield_per=500)) as rows:
            for batch in rows.mappings().partitions(500):
                target.execute(table.insert(), [dict(row) for row in batch])
                count += len(batch)
        if count != target.scalar(select(func.count()).select_from(table)):
            raise ValueError("Incomplete data transfer")
