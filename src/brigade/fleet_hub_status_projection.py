"""Materialized winning event keys used by Fleet Hub status reads."""

from __future__ import annotations

import sqlite3


TABLE = "fleet_latest_status"
TABLE_DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    scope_key TEXT NOT NULL,
    node_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    digest TEXT NOT NULL,
    received_at TEXT,
    PRIMARY KEY (scope_key, run_id)
)"""
# Keep the cursor ordering from the API, including runs whose node and run IDs
# tie with a Grok Bot run. The index lets SQLite seek directly to a later page.
PAGE_KEY = "node_id, run_id, CASE WHEN scope_key = 'grokbot' THEN 'grokbot' ELSE 'node' END, digest"
PAGE_INDEX = "fleet_latest_status_page"
PAGE_INDEX_DDL = f"CREATE INDEX IF NOT EXISTS {PAGE_INDEX} ON {TABLE} ({PAGE_KEY})"
RECEIPT_INDEX = "fleet_latest_status_received"
ACTIVE_INDEX = "fleet_latest_status_active"
# SQLite treats these special strings as the current time. A journal receipt
# is a stored instant and the expression index must be deterministic.
ACTIVE_RECEIPT = (
    "CASE WHEN lower(trim(received_at)) NOT IN ('now', 'subsec', 'subsecond') THEN julianday(received_at) END"
)
WINNER_INDEX = "events_status_winner"

_COLUMNS = "scope_key, node_id, run_id, sequence, digest, received_at"
_WINNER_ORDER = "sequence DESC, received_at DESC, digest DESC"


def _scope(prefix: str = "") -> str:
    return f"CASE WHEN {prefix}harness = 'grokbot' THEN 'grokbot' ELSE 'node:' || {prefix}node_id END"


def _rank(prefix: str) -> str:
    # Older event schemas allow a NULL receipt. SQLite's DESC order puts those last.
    return f"({prefix}.sequence, {prefix}.received_at IS NOT NULL, coalesce({prefix}.received_at, ''), {prefix}.digest)"


_UPSERT = (
    "ON CONFLICT(scope_key, run_id) DO UPDATE SET node_id=excluded.node_id, "
    "sequence=excluded.sequence, digest=excluded.digest, received_at=excluded.received_at "
    f"WHERE {_rank('excluded')} > {_rank(TABLE)}"
)
BACKFILL_SQL = (
    f"INSERT INTO {TABLE} ({_COLUMNS}) "
    f"SELECT {_COLUMNS} FROM (SELECT {_scope()} AS scope_key, e.*, "
    f"ROW_NUMBER() OVER (PARTITION BY {_scope()}, run_id ORDER BY {_WINNER_ORDER}) AS rn "
    "FROM events e) WHERE rn = 1"
)
_INSERT_NEW = (
    f"INSERT INTO {TABLE} ({_COLUMNS}) "
    f"VALUES ({_scope('NEW.')}, NEW.node_id, NEW.run_id, NEW.sequence, NEW.digest, NEW.received_at) {_UPSERT};"
)
# A single ordered seek replaces the winner, even when many events share
# the same sequence and receipt and retention deletes them in winner order.
_REPLACE_OLD_WINNER = (
    f"DELETE FROM {TABLE} WHERE scope_key = ({_scope('OLD.')}) "
    "AND (node_id, run_id, sequence, digest) = (OLD.node_id, OLD.run_id, OLD.sequence, OLD.digest); "
    f"INSERT INTO {TABLE} ({_COLUMNS}) "
    f"SELECT ({_scope('OLD.')}), node_id, run_id, sequence, digest, received_at FROM events "
    f"WHERE changes() > 0 AND ({_scope()}) = ({_scope('OLD.')}) AND run_id = OLD.run_id "
    f"ORDER BY {_WINNER_ORDER} LIMIT 1;"
)
_TRIGGERS = {
    "insert": ("INSERT", _INSERT_NEW),
    "update": ("UPDATE OF node_id, run_id, sequence, digest, received_at, harness", _REPLACE_OLD_WINNER + _INSERT_NEW),
    "delete": ("DELETE", _REPLACE_OLD_WINNER),
}
_SCHEMA_OBJECTS = (
    ("table", TABLE, TABLE_DDL),
    ("index", PAGE_INDEX, PAGE_INDEX_DDL),
    ("index", RECEIPT_INDEX, f"CREATE INDEX IF NOT EXISTS {RECEIPT_INDEX} ON {TABLE} (received_at DESC)"),
    ("index", ACTIVE_INDEX, f"CREATE INDEX IF NOT EXISTS {ACTIVE_INDEX} ON {TABLE} ({ACTIVE_RECEIPT})"),
    (
        "index",
        WINNER_INDEX,
        f"CREATE INDEX IF NOT EXISTS {WINNER_INDEX} ON events ({_scope()}, run_id, {_WINNER_ORDER})",
    ),
    *(
        (
            "trigger",
            f"{TABLE}_{name}",
            f"CREATE TRIGGER IF NOT EXISTS {TABLE}_{name} AFTER {event} ON events BEGIN {sql} END",
        )
        for name, (event, sql) in _TRIGGERS.items()
    ),
)


# The Rust reader requires the same group. SQLite lists explicit indexes
# separately, so a surviving table alone is insufficient to trust its rows.
_READY_SQL = "SELECT COUNT(*) FROM sqlite_schema WHERE " + " OR ".join(
    f"(type = '{kind}' AND name = '{name}')" for kind, name, _ in _SCHEMA_OBJECTS
)


def ready(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute(_READY_SQL).fetchone()[0] == len(_SCHEMA_OBJECTS))


def missing_schema(existing: set[tuple[str, str]]) -> list[str]:
    absent = [(kind, ddl) for kind, name, ddl in _SCHEMA_OBJECTS if (kind, name) not in existing]
    if not absent:
        return []
    repair = [ddl for _, ddl in absent]
    # A missing trigger means writes could have been missed. Rebuild from the
    # journal, including removing rows for events deleted in the meantime.
    if any(kind != "index" for kind, _ in absent):
        repair.extend((f"DELETE FROM {TABLE}", BACKFILL_SQL))
    return repair


def ensure_schema(conn: sqlite3.Connection) -> None:
    existing = {(kind, name) for kind, name in conn.execute("SELECT type, name FROM sqlite_master")}
    for sql in missing_schema(existing):
        conn.execute(sql)
