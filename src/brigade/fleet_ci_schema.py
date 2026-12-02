"""Additive CI observation storage. No provider clients belong on the Hub."""

from __future__ import annotations

import sqlite3


LOCAL_GATE_SCHEMA_OBJECTS = (
    (
        "table",
        "ci_local_gates",
        "CREATE TABLE IF NOT EXISTS ci_local_gates (repo TEXT NOT NULL, node_id TEXT NOT NULL, run_id TEXT NOT NULL, "
        "head_sha TEXT NOT NULL, receipt_digest TEXT NOT NULL, command_digest TEXT NOT NULL, result TEXT NOT NULL, "
        "scoreable INTEGER NOT NULL, observed_at TEXT NOT NULL, PRIMARY KEY(repo, node_id, run_id))",
    ),
    (
        "index",
        "ci_local_gates_recent",
        "CREATE INDEX IF NOT EXISTS ci_local_gates_recent ON ci_local_gates(repo, observed_at DESC)",
    ),
)


PR_SNAPSHOT_SCHEMA_OBJECTS = (
    (
        "table",
        "ci_pr_snapshots",
        "CREATE TABLE IF NOT EXISTS ci_pr_snapshots (repo TEXT PRIMARY KEY, "
        "repair_started_at TEXT NOT NULL, payload TEXT NOT NULL)",
    ),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in (
        "CREATE TABLE IF NOT EXISTS ci_runs (repo TEXT NOT NULL, object_id INTEGER NOT NULL, "
        "attempt INTEGER NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL, "
        "PRIMARY KEY(repo, object_id, attempt))",
        "CREATE TABLE IF NOT EXISTS ci_check_runs (repo TEXT NOT NULL, kind TEXT NOT NULL, "
        "object_id INTEGER NOT NULL, attempt INTEGER NOT NULL, updated_at TEXT NOT NULL, "
        "payload TEXT NOT NULL, PRIMARY KEY(repo, kind, object_id, attempt))",
        "CREATE TABLE IF NOT EXISTS ci_repo_state (repo TEXT PRIMARY KEY, visibility TEXT NOT NULL DEFAULT 'unknown', "
        "snapshot TEXT, observed_at TEXT, last_event_received TEXT, last_reconciled TEXT, refresh_requested TEXT)",
        "CREATE TABLE IF NOT EXISTS ci_invalidations (repo TEXT NOT NULL, head TEXT NOT NULL, "
        "received_at TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(repo, head))",
        "CREATE TABLE IF NOT EXISTS ci_relay_watermarks (repo TEXT NOT NULL, relay TEXT NOT NULL, "
        "cursor INTEGER NOT NULL, PRIMARY KEY(repo, relay))",
    ):
        conn.execute(statement)
    for _, _, statement in (*LOCAL_GATE_SCHEMA_OBJECTS, *PR_SNAPSHOT_SCHEMA_OBJECTS):
        conn.execute(statement)
