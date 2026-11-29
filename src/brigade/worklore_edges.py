"""Dependency edges and readiness for Fleet Hub work records."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from itertools import islice
from typing import Any, Mapping

from .work_cmd import edges as graph
from .worklore_store import WorkloreConflict, WorkloreNotFound, _in_transaction, _mint_id, _parse_limit, _utc_now
from .worklore_validate import TERMINAL_STATUSES, WorkloreValidationError

READY_PAGE_DEFAULT = 50
READY_MAX_ITEMS = 2000
READY_MAX_EDGES = 4000

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS work_edges (
        edge_id TEXT PRIMARY KEY,
        source_work_id TEXT NOT NULL REFERENCES work_items(work_id) ON DELETE RESTRICT,
        target_work_id TEXT NOT NULL REFERENCES work_items(work_id) ON DELETE RESTRICT,
        edge_type TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (source_work_id, target_work_id, edge_type)
    )
    """,
    "CREATE INDEX IF NOT EXISTS work_edges_target ON work_edges (target_work_id, edge_type)",
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the optional edge table in the caller's write transaction."""
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)


def _has_edges_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'work_edges'").fetchone() is not None
    )


def _edge(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    return {"id": row[0], "source": row[1], "target": row[2], "type": row[3], "created_at": row[4]}


def _graph_rows(conn: sqlite3.Connection, query: str, cap: int | None) -> Iterable[Any]:
    if cap is None:
        return conn.execute(query)
    rows = conn.execute(query + " LIMIT ?", (cap + 1,)).fetchall()
    if len(rows) > cap:
        raise WorkloreConflict(
            f"ready view supports at most {READY_MAX_ITEMS} work items and {READY_MAX_EDGES} dependency edges",
            code="ready-graph-too-large",
        )
    return rows


def _ledger(conn: sqlite3.Connection, *, bounded: bool = False) -> dict[str, Any]:
    tasks = []
    for work_id, title, status, priority, created_at in _graph_rows(
        conn,
        "SELECT work_id, title, status, priority, created_at FROM work_items",
        READY_MAX_ITEMS if bounded else None,
    ):
        if status == "ready":
            projected = "pending"
        elif status in TERMINAL_STATUSES:
            projected = "done"
        else:
            projected = "in_progress"
        tasks.append(
            {"id": work_id, "text": title, "status": projected, "priority": priority, "created_at": created_at}
        )
    edges = []
    if _has_edges_table(conn):
        edges = [
            _edge(row)
            for row in _graph_rows(
                conn,
                "SELECT edge_id, source_work_id, target_work_id, edge_type, created_at FROM work_edges",
                READY_MAX_EDGES if bounded else None,
            )
        ]
    return {"version": graph.TASK_LEDGER_VERSION, "tasks": tasks, "edges": edges}


def add_edge(conn: sqlite3.Connection, raw: object) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, Mapping):
        raise WorkloreValidationError("edge body must be an object", code="field-bound")
    if set(raw) - {"source", "target", "type"}:
        raise WorkloreValidationError("unknown edge field", code="unknown-field")
    source, target, edge_type = raw.get("source"), raw.get("target"), raw.get("type")
    if not all(isinstance(value, str) and value for value in (source, target, edge_type)):
        raise WorkloreValidationError("source, target, and type are required", code="field-bound")

    if edge_type not in graph.READINESS_EDGE_TYPES:
        raise WorkloreValidationError("type must be blocks or parent-child", code="field-bound")

    def write() -> tuple[dict[str, Any], bool]:
        try:
            edge, created = graph.add_edge_to_ledger(
                _ledger(conn), source=str(source), target=str(target), edge_type=str(edge_type)
            )
        except graph.EdgeError as exc:
            if exc.reason in {graph.REASON_UNKNOWN_SOURCE, graph.REASON_UNKNOWN_TARGET}:
                raise WorkloreNotFound(str(exc)) from None
            if exc.reason in {graph.REASON_DEPENDENCY_CYCLE, graph.REASON_SELF_EDGE}:
                raise WorkloreConflict("dependency cycle rejected", code="dependency-cycle") from None
            raise WorkloreValidationError(str(exc), code="field-bound") from None
        if not created:
            return edge, False
        edge.update(id=_mint_id("wle-"), created_at=_utc_now())
        ensure_schema(conn)
        conn.execute(
            "INSERT INTO work_edges (edge_id, source_work_id, target_work_id, edge_type, created_at) VALUES (?, ?, ?, ?, ?)",
            (edge["id"], edge["source"], edge["target"], edge["type"], edge["created_at"]),
        )
        return edge, True

    return _in_transaction(conn, write)


def add_edges(conn: sqlite3.Connection, raw: object) -> dict[str, int]:
    """Validate an edge batch against one graph snapshot, then commit it atomically."""
    if not isinstance(raw, list) or len(raw) > READY_MAX_EDGES:
        raise WorkloreValidationError(
            f"edges must be an array with at most {READY_MAX_EDGES} entries", code="field-bound"
        )
    parsed: list[tuple[str, str, str]] = []
    for edge in raw:
        if not isinstance(edge, Mapping) or set(edge) - {"source", "target", "type"}:
            raise WorkloreValidationError("edge must contain source, target, and type", code="field-bound")
        source, target, edge_type = edge.get("source"), edge.get("target"), edge.get("type")
        if not (
            isinstance(source, str)
            and source
            and isinstance(target, str)
            and target
            and isinstance(edge_type, str)
            and edge_type
        ):
            raise WorkloreValidationError("source, target, and type are required", code="field-bound")
        if edge_type not in graph.READINESS_EDGE_TYPES:
            raise WorkloreValidationError("type must be blocks or parent-child", code="field-bound")
        parsed.append((source, target, edge_type))

    def write() -> dict[str, int]:
        ledger = _ledger(conn)
        staged: list[dict[str, str]] = []
        for source, target, edge_type in parsed:
            try:
                edge, created = graph.add_edge_to_ledger(ledger, source=source, target=target, edge_type=edge_type)
            except graph.EdgeError as exc:
                if exc.reason in {graph.REASON_UNKNOWN_SOURCE, graph.REASON_UNKNOWN_TARGET}:
                    raise WorkloreNotFound(str(exc)) from None
                if exc.reason in {graph.REASON_DEPENDENCY_CYCLE, graph.REASON_SELF_EDGE}:
                    raise WorkloreConflict("dependency cycle rejected", code="dependency-cycle") from None
                raise WorkloreValidationError(str(exc), code="field-bound") from None
            if created:
                staged.append(edge)

        ensure_schema(conn)
        now = _utc_now()
        for edge in staged:
            edge_id = _mint_id("wle-")
            conn.execute(
                "INSERT INTO work_edges (edge_id, source_work_id, target_work_id, edge_type, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (edge_id, edge["source"], edge["target"], edge["type"], now),
            )
        return {"created": len(staged), "unchanged": len(parsed) - len(staged)}

    return _in_transaction(conn, write)


def remove_edge(conn: sqlite3.Connection, edge_id: str) -> dict[str, Any]:
    def write() -> dict[str, Any]:
        if _has_edges_table(conn):
            row = conn.execute(
                "DELETE FROM work_edges WHERE edge_id = ? "
                "RETURNING edge_id, source_work_id, target_work_id, edge_type, created_at",
                (edge_id,),
            ).fetchone()
            if row is not None:
                return _edge(row)
        raise WorkloreNotFound("work edge not found")

    return _in_transaction(conn, write)


def ready(conn: sqlite3.Connection, *, limit: object = READY_PAGE_DEFAULT) -> dict[str, Any]:
    """Read items and edges from one snapshot without initializing the edge table."""
    page_size = _parse_limit(limit)
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        ledger = _ledger(conn, bounded=True)
    finally:
        if owns_snapshot:
            conn.rollback()
    claimable = list(islice(graph.iter_ready_tasks(ledger), page_size + 1))
    items = [
        {
            "work_id": item["id"],
            "title": item["text"],
            "status": "ready",
            "priority": item["priority"],
            "created_at": item["created_at"],
        }
        for item in claimable[:page_size]
    ]
    return {"items": items, "ready_count": len(items), "truncated": len(claimable) > page_size}


def assert_claimable(conn: sqlite3.Connection, work_id: str) -> None:
    """Apply local ledger dependency rules before granting a new claim."""
    if (
        not _has_edges_table(conn)
        or conn.execute(
            "SELECT 1 FROM work_edges WHERE source_work_id = ? OR target_work_id = ? LIMIT 1",
            (work_id, work_id),
        ).fetchone()
        is None
    ):
        return
    reason = graph.dependency_refusal(_ledger(conn), work_id)
    if reason == "parent_not_startable":
        raise WorkloreConflict("parent work item cannot be claimed", code="parent-not-startable")
    if reason == "open_blockers":
        raise WorkloreConflict("work item has open blockers", code="open-blockers")
    if reason is not None:
        raise WorkloreConflict("work item has invalid dependencies", code="dependency-conflict")
