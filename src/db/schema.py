"""Forward-only Gateway migrations. Freeze each revision independently of future ORM changes."""

from __future__ import annotations

from sqlalchemy import BigInteger, Connection, inspect, text
from sqlmodel import SQLModel

from src.db import models  # noqa: F401 - register the Gateway tables

REVISION = 2

# Revision 1 is the original Vault. SQLite already provides a hidden rowid.
# PostgreSQL allocates it after the Audit writer has acquired the append lock.
_BASELINE = (
    """CREATE TABLE IF NOT EXISTS agents (
        agent_id TEXT PRIMARY KEY NOT NULL, public_key_pem TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mandates (
        mandate_id TEXT PRIMARY KEY NOT NULL, agent_id TEXT NOT NULL, payload TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS denylist (
        agent_id TEXT PRIMARY KEY NOT NULL, added_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS idempotency_keys (
        event_id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS audit (
        entry_id TEXT PRIMARY KEY NOT NULL, timestamp TEXT NOT NULL, agent_id TEXT,
        mandate_id TEXT, action TEXT NOT NULL, outcome TEXT NOT NULL, request_hash TEXT,
        response_hash TEXT, metadata_json TEXT, previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS checkout_orders (
        mandate_id TEXT PRIMARY KEY NOT NULL, amount_paise BIGINT NOT NULL, order_id TEXT UNIQUE)""",
)

# Revision 2 preserves pending legacy reservations without inventing attempt IDs.
_ATTEMPTS = """CREATE TABLE IF NOT EXISTS checkout_attempts (
    mandate_id TEXT PRIMARY KEY NOT NULL, attempt_id TEXT NOT NULL,
    FOREIGN KEY(mandate_id) REFERENCES checkout_orders(mandate_id) ON DELETE CASCADE)"""


def _revision(db: Connection) -> int:
    tables = set(inspect(db).get_table_names())
    if "acit_schema" not in tables:
        if db.dialect.name == "postgresql" and tables.intersection(SQLModel.metadata.tables):
            raise ValueError("Unversioned PostgreSQL schema, use an empty database")
        return 0
    versions = db.exec_driver_sql("SELECT revision FROM acit_schema").scalars().all()
    if len(versions) != 1 or versions[0] not in (1, REVISION):
        raise ValueError("Unsupported Gateway schema revision")
    required = set(SQLModel.metadata.tables)
    if versions[0] == 1:
        required.remove("checkout_attempts")
    if not required <= tables:
        raise ValueError("Incomplete Gateway schema")
    return int(versions[0])


def current(db: Connection) -> bool:
    """Require an explicit PostgreSQL upgrade. SQLite retains automatic startup upgrades."""
    ready = _revision(db) == REVISION
    if db.dialect.name == "postgresql":
        if not ready:
            raise ValueError("Run python -m src.migrate before starting PostgreSQL services")
        _validate(db)
    return ready


def _validate(db: Connection) -> None:
    schema = inspect(db)
    for table in SQLModel.metadata.sorted_tables:
        columns = {c["name"] for c in schema.get_columns(table.name)}
        keys = schema.get_pk_constraint(table.name)["constrained_columns"]
        if not set(table.columns.keys()) <= columns or keys != table.primary_key.columns.keys():
            raise ValueError("Incompatible Gateway schema")
    if db.dialect.name == "postgresql":
        audit = {c["name"]: c for c in schema.get_columns("audit")}
        orders = {c["name"]: c for c in schema.get_columns("checkout_orders")}
        position = audit.get("rowid")
        if (
            not position
            or position["nullable"]
            or not isinstance(position["type"], BigInteger)
            or not position.get("identity", {}).get("always")
            or not any(
                c["column_names"] == ["rowid"] for c in schema.get_unique_constraints("audit")
            )
            or not isinstance(orders["amount_paise"]["type"], BigInteger)
        ):
            raise ValueError("Incompatible PostgreSQL schema")
    unique = schema.get_unique_constraints("checkout_orders")
    if not any(c["column_names"] == ["order_id"] for c in unique):
        raise ValueError("Missing unique provider binding in schema")
    if not any(
        fk["constrained_columns"] == ["mandate_id"]
        and fk["referred_table"] == "checkout_orders"
        and fk["referred_columns"] == ["mandate_id"]
        and fk["options"].get("ondelete") == "CASCADE"
        for fk in schema.get_foreign_keys("checkout_attempts")
    ):
        raise ValueError("Missing reservation cascade in schema")


def upgrade(db: Connection) -> None:
    """Serialize concurrent installers and commit DDL and revision together."""
    postgres = db.dialect.name == "postgresql"
    if postgres:
        db.exec_driver_sql("SELECT pg_advisory_xact_lock(17491002)")
    else:
        db.exec_driver_sql("BEGIN IMMEDIATE")
    revision = _revision(db)
    if revision == 0:
        for statement in _BASELINE:
            db.exec_driver_sql(statement)
        if postgres:
            db.exec_driver_sql(
                "ALTER TABLE audit ADD COLUMN rowid BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE"
            )
        db.exec_driver_sql("CREATE TABLE acit_schema (revision INTEGER PRIMARY KEY NOT NULL)")
    if revision < 2:
        db.exec_driver_sql(_ATTEMPTS)
    _validate(db)
    if revision != REVISION:
        db.exec_driver_sql("DELETE FROM acit_schema")
        db.execute(text("INSERT INTO acit_schema VALUES (:revision)"), {"revision": REVISION})
