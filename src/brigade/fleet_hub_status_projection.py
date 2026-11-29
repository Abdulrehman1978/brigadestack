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
# Re-rank only when a winning row is edited or removed. The two branches use
# the event indexes for normal runs and for Grok Bot runs that span nodes.
_REPLACE_OLD_WINNER = (
    f"DELETE FROM {TABLE} WHERE scope_key = ({_scope('OLD.')}) "
    "AND (node_id, run_id, sequence, digest) = (OLD.node_id, OLD.run_id, OLD.sequence, OLD.digest); "
    f"INSERT INTO {TABLE} ({_COLUMNS}) "
    f"SELECT ({_scope('OLD.')}), node_id, run_id, sequence, digest, received_at FROM ("
    "SELECT node_id, run_id, sequence, digest, received_at FROM events "
    "WHERE OLD.harness IS NOT 'grokbot' AND harness IS NOT 'grokbot' "
    "AND node_id = OLD.node_id AND run_id = OLD.run_id UNION ALL "
    "SELECT node_id, run_id, sequence, digest, received_at FROM events "
    "WHERE OLD.harness = 'grokbot' AND harness = 'grokbot' AND run_id = OLD.run_id) "
    f"WHERE changes() > 0 ORDER BY {_WINNER_ORDER} LIMIT 1;"
)
_TRIGGERS = {
    "insert": ("INSERT", _INSERT_NEW),
    "update": ("UPDATE OF node_id, run_id, sequence, digest, received_at, harness", _REPLACE_OLD_WINNER + _INSERT_NEW),
    "delete": ("DELETE", _REPLACE_OLD_WINNER),
}
_SCHEMA_OBJECTS = (
    ("table", TABLE, TABLE_DDL),
    ("index", PAGE_INDEX, PAGE_INDEX_DDL),
    *(
        (
            "trigger",
            f"{TABLE}_{name}",
            f"CREATE TRIGGER IF NOT EXISTS {TABLE}_{name} AFTER {event} ON events BEGIN {sql} END",
        )
        for name, (event, sql) in _TRIGGERS.items()
    ),
)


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
