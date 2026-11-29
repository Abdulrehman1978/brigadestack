from __future__ import annotations

import random
from contextlib import closing
from types import SimpleNamespace

import pytest

from brigade import fleet_hub, fleet_hub_api_http, fleet_hub_status


def _event(node: str, run: str, sequence: int, digest: str, *, harness: str | None = None) -> dict:
    return {
        "node_id": node,
        "run_id": run,
        "state": "run.started",
        "ts": "2099-01-01T00:00:00Z",
        "sequence": sequence,
        "digest": digest,
        "harness": harness,
    }


def _assert_projection(conn):
    projected = conn.execute(
        "SELECT node_id,run_id,sequence,digest,received_at FROM fleet_latest_status ORDER BY node_id,run_id,digest"
    ).fetchall()
    ranked = conn.execute(
        "SELECT node_id,run_id,sequence,digest,received_at FROM ("
        "SELECT e.*,ROW_NUMBER() OVER ("
        "PARTITION BY CASE WHEN harness = 'grokbot' THEN 'grokbot' ELSE 'node:' || node_id END,run_id "
        "ORDER BY sequence DESC,received_at DESC,digest DESC) rn FROM events e"
        ") WHERE rn=1 ORDER BY node_id,run_id,digest"
    ).fetchall()
    assert projected == ranked


@pytest.mark.parametrize("seed", range(10))
def test_projection_matches_ranked_event_histories(tmp_path, seed):
    with closing(fleet_hub.init_db(tmp_path / "hub.db")) as conn:
        rng = random.Random(seed)
        for index in range(160):
            node = f"node-{rng.randrange(5)}"
            run = f"run-{rng.randrange(12)}"
            sequence = rng.randrange(8)
            harness = rng.choice([None, "claude", "grokbot"])
            receipt = f"2026-01-01T00:00:0{rng.randrange(3)}+00:00"
            conn.execute(
                "INSERT INTO events (node_id, run_id, sequence, digest, harness, ts, state, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'run.started', ?)",
                (node, run, sequence, f"digest-{index:03d}", harness, receipt, receipt),
            )
        conn.commit()
        _assert_projection(conn)

        conn.execute("UPDATE events SET harness = 'grokbot', received_at = '2026-01-02' WHERE sequence = 4")
        _assert_projection(conn)
        conn.execute("DELETE FROM events WHERE sequence >= 6")
        _assert_projection(conn)
        conn.rollback()
        _assert_projection(conn)


def test_current_schema_database_backfills_projection(tmp_path):
    path = tmp_path / "hub.db"
    conn = fleet_hub.init_db(path)
    fleet_hub.store_events(conn, _event("node-a", "run-a", 1, "digest-a"))
    for event in ("insert", "update", "delete"):
        conn.execute(f"DROP TRIGGER fleet_latest_status_{event}")
    conn.execute("DROP TABLE fleet_latest_status")
    conn.commit()
    conn.close()

    repaired = fleet_hub.init_db(path)
    try:
        assert repaired.execute("SELECT node_id,run_id,sequence,digest FROM fleet_latest_status").fetchall() == [
            ("node-a", "run-a", 1, "digest-a")
        ]
        assert repaired.execute("PRAGMA user_version").fetchone() == (fleet_hub.SCHEMA_VERSION,)
    finally:
        repaired.close()


@pytest.mark.parametrize("progress_opcodes", [1, 100_000])
def test_python_read_budget_fails_closed(tmp_path, monkeypatch, progress_opcodes):
    path = tmp_path / "hub.db"
    with closing(fleet_hub.init_db(path)) as conn:
        fleet_hub.store_events(conn, _event("node-a", "run-a", 1, "digest-a"))

    replies = []

    class Request:
        def _bearer(self):
            return "fake-token"

        def _caller(self, _conn):
            return True, None

        def _send_json(self, status, payload):
            replies.append((status, payload))

    hub = SimpleNamespace(
        open_db=fleet_hub.open_db,
        db_path=path,
        token="fake-token",
        deck=SimpleNamespace(stale_history_after_seconds=60),
    )
    ticks = iter((0.0, 3.0, 3.0, 3.0))
    monkeypatch.setattr(fleet_hub_api_http, "time", SimpleNamespace(monotonic=lambda: next(ticks, 3.0)))
    monkeypatch.setattr(fleet_hub_api_http, "READ_PROGRESS_OPCODES", progress_opcodes)

    fleet_hub_api_http.serve_get(Request(), hub, "/status", "")

    assert replies == [(503, {"error": "hub busy", "reason": "reader-timeout"})]


def test_initialized_status_read_uses_projection_not_window_ranking(tmp_path):
    conn = fleet_hub.init_db(tmp_path / "hub.db")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        assert fleet_hub_status.latest_status(conn, include_all=True) == []
    finally:
        conn.set_trace_callback(None)
        conn.close()
    assert any("fleet_latest_status" in statement for statement in statements)
    assert not any("ROW_NUMBER" in statement for statement in statements)


def test_repair_rebuilds_a_projection_after_a_missing_trigger(tmp_path):
    path = tmp_path / "hub.db"
    with closing(fleet_hub.init_db(path)) as conn:
        fleet_hub.store_events(conn, _event("node-a", "run-a", 1, "digest-a"))
        conn.execute("DROP TRIGGER fleet_latest_status_delete")
        conn.execute("DELETE FROM events")
        conn.commit()
    with closing(fleet_hub.init_db(path)) as conn:
        assert fleet_hub_status.latest_status(conn, include_all=True) == []
        _assert_projection(conn)


def test_board_window_is_applied_after_ranking(tmp_path):
    with closing(fleet_hub.init_db(tmp_path / "hub.db")) as conn:
        conn.executemany(
            "INSERT INTO events (node_id, run_id, sequence, digest, state, ts, received_at) "
            "VALUES ('node-a', 'run-a', ?, ?, 'run.started', ?, ?)",
            [(2, "winner", "2026-01-01", "2026-01-01"), (1, "late", "2026-01-01", "2026-01-03")],
        )
        assert conn.execute(fleet_hub_status.board_latest_sql(windowed=True), ("2026-01-02", 10, 0)).fetchall() == []
