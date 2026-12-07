"""Exercise Machines board event freshness without a server or a live journal."""

import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import Message

import pytest

from brigade import fleet_command_deck, fleet_hub, fleet_hub_http, fleet_hub_status

NOW = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
TOKEN = "fixture-admin"


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def seed_event(conn, patch, node_id, received_at, *, run_id="sample-run", state="run.dispatch.observed"):
    stamp = (NOW - timedelta(minutes=received_at)).isoformat() if isinstance(received_at, int) else received_at
    patch.setattr(fleet_hub, "_utc_now", lambda: stamp)
    fleet_hub.store_events(
        conn,
        {
            "node_id": node_id,
            "run_id": run_id,
            "sequence": 1,
            "digest": "fixture-event",
            "repo": "sample-repo",
            "seat": "worker",
            "harness": "codex",
            "state": state,
            "ts": NOW.isoformat(),
        },
    )


def seed_example(conn, patch):
    seed_event(conn, patch, "node-alpha", 10)
    seed_event(conn, patch, "node-bravo", 31, state="run.paused")


def render_board(db, patch, *, query="", admin=True):
    patch.setattr(fleet_hub_http, "datetime", FixedClock)
    handler_type = fleet_hub_http.make_handler(TOKEN, db)
    handler = object.__new__(handler_type)
    handler.path = "/view/machines" + (f"?{query}" if query else "")
    handler.headers = Message()
    if admin:
        handler.headers["Authorization"] = f"Bearer {TOKEN}"
    else:
        patch.setattr(handler, "_cookie_authorized", lambda *, deadline: True)
    response = []
    patch.setattr(handler, "_send_html", lambda status, body, **_kwargs: response.append((status, body)))
    patch.setattr(handler, "_send_json", lambda status, body, **_kwargs: response.append((status, body)))
    handler.do_GET()
    [(status, body)] = response
    assert status == 200, body
    return body


@pytest.fixture
def board_db(tmp_path, monkeypatch):
    db = tmp_path / "fixture" / "board.db"
    with closing(fleet_hub.init_db(db)) as conn:
        seed_example(conn, monkeypatch)
    return db


def card(page, node_id):
    return re.search(rf'<article class="machine-card" data-node="{node_id}">.*?</article>', page, re.S)[0]


def test_recent_and_quiet(board_db, monkeypatch):
    page = render_board(board_db, monkeypatch)
    assert "recent Brigade events (last event 10m 00s ago)" in card(page, "node-alpha")
    assert "no Brigade events for over 30m" in card(page, "node-bravo")
    assert "1 quiet among machines shown</p>" in page


def test_boundary_and_unknown_timestamps(board_db, monkeypatch):
    with closing(fleet_hub.open_db(board_db)) as conn:
        seed_event(conn, monkeypatch, "node-boundary", 30)
        seed_event(conn, monkeypatch, "node-garbage", "invalid")
        seed_event(conn, monkeypatch, "node-future", -1)
    monkeypatch.setattr(
        fleet_hub_http.fleet_hub_messages, "unread_counts", lambda _conn, **_kwargs: {"node-missing": 1}
    )

    page = render_board(board_db, monkeypatch)
    assert "recent Brigade events (last event 30m 00s ago)" in card(page, "node-boundary")
    for node_id in ("node-missing", "node-garbage", "node-future"):
        assert "Brigade event freshness unknown" in card(page, node_id)
    assert "1 quiet among machines shown</p>" in page


def test_exact_lookup_includes_event_outside_bounded_runs(board_db, monkeypatch):
    with closing(fleet_hub.open_db(board_db)) as conn:
        seed_event(conn, monkeypatch, "node-bravo", 10, run_id="omitted-run", state="run.completed")
    monkeypatch.setattr(fleet_hub_status, "MACHINE_RUN_LIMIT", 1)

    page = render_board(board_db, monkeypatch, query="attention=1")
    bravo = card(page, "node-bravo")
    assert "sample-run" in bravo
    assert "omitted-run" not in bravo
    assert "older runs omitted" in bravo
    assert "recent Brigade events (last event 10m 00s ago)" in bravo
    assert "0 quiet among machines shown (filters active)" in page


@pytest.mark.parametrize(
    ("query", "shown", "hidden", "quiet"),
    [("node=node-alpha", "node-alpha", "node-bravo", 0), ("attention=1", "node-bravo", "node-alpha", 1)],
)
def test_filtered_count(board_db, monkeypatch, query, shown, hidden, quiet):
    page = render_board(board_db, monkeypatch, query=query)
    assert card(page, shown)
    assert f'data-node="{hidden}"' not in page
    assert f"{quiet} quiet among machines shown (filters active)" in page


def test_read_only_view_never_looks_up_hidden_machine(board_db, monkeypatch):
    with closing(fleet_hub.open_db(board_db)) as conn:
        seed_event(conn, monkeypatch, "node-hidden", 42, state="run.completed")
    monkeypatch.setattr(fleet_hub_http.fleet_hub_messages, "unread_counts", lambda _conn, **_kwargs: {"node-hidden": 1})
    calls = []
    fetch_last_heard = fleet_command_deck.fetch_last_heard

    def record_lookup(conn, node_ids):
        calls.append(set(node_ids))
        return fetch_last_heard(conn, node_ids)

    monkeypatch.setattr(fleet_command_deck, "fetch_last_heard", record_lookup)
    admin_page = render_board(board_db, monkeypatch)
    read_only_page = render_board(board_db, monkeypatch, admin=False)
    assert calls == [{"node-alpha", "node-bravo", "node-hidden"}, {"node-alpha", "node-bravo"}]
    assert "2 quiet among machines shown</p>" in admin_page
    assert 'data-node="node-hidden"' not in read_only_page
    assert "1 quiet among machines shown</p>" in read_only_page
