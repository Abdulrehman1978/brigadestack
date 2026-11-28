from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from brigade import fleet_client, fleet_hub, fleet_hub_sessions

NODE = "00000000-0000-4000-8000-000000000001"


@pytest.fixture()
def hub(tmp_path):
    db = tmp_path / "hub.db"
    host = "127.0.0.1"  # content-guard: allow infrastructure/loopback-ipv4
    server = fleet_hub.make_server(host, 0, db, "fixture-admin-token", allow_admin_writes=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{server.server_address[0]}:{server.server_address[1]}", db
    finally:
        server.shutdown()
        server.server_close()


def _get(base: str, path: str) -> tuple[int, dict]:
    request = urllib.request.Request(base + path, headers={"Authorization": "Bearer fixture-admin-token"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _session(conn, session_id: str) -> None:
    status, _payload = fleet_hub_sessions.handle_session(
        conn,
        {
            "action": "upsert",
            "node_id": NODE,
            "harness": "codex",
            "session_id": session_id,
            "repo_identity": "example/project",
            "identity_scope": "fleet",
            "repo_label": "project",
            "checkout_path": "project-checkout",
            "branch": "main",
            "dirty_paths": [],
            "dirty_truncated": False,
            "ttl_seconds": 900,
        },
        caller_node=None,
    )
    assert status == 200


def test_read_endpoints_use_stable_key_pages_and_end_with_null_cursor(hub):
    base, db = hub
    conn = fleet_hub.open_db(db)
    try:
        fleet_hub.store_events(
            conn,
            [
                {
                    "node_id": NODE,
                    "run_id": run,
                    "state": "run.started",
                    "ts": "2099-01-01T00:00:00Z",
                    "sequence": 1,
                    "digest": f"digest-{run}",
                }
                for run in ("run-c", "run-a", "run-b")
            ],
        )
        for target in ("target-c", "target-a", "target-b"):
            fleet_hub.handle_claim(
                conn, {"action": "acquire", "target": target, "node_id": NODE, "holder": f"holder-{target}"}
            )
        for session_id in ("session-c", "session-a", "session-b"):
            _session(conn, session_id)
    finally:
        conn.close()

    for path, field, key in (
        ("/status", "runs", lambda row: (row["node_id"], row["run_id"])),
        ("/claims", "claims", lambda row: (row["target"],)),
        ("/sessions", "sessions", lambda row: (row["node_id"], row["harness"], row["session_id"])),
    ):
        status, first = _get(base, path + "?limit=2")
        assert status == 200
        assert [key(row) for row in first[field]] == sorted(key(row) for row in first[field])
        assert first["next_cursor"]

        if path == "/sessions":
            conn = fleet_hub.open_db(db)
            try:
                _session(conn, "session-c")  # A heartbeat must not change page membership.
            finally:
                conn.close()

        cursor = urllib.parse.quote(first["next_cursor"])
        status, last = _get(base, f"{path}?limit=2&cursor={cursor}")
        assert status == 200
        assert len(last[field]) == 1
        assert last["next_cursor"] is None
        assert not ({key(row) for row in first[field]} & {key(row) for row in last[field]})


@pytest.mark.parametrize("path", ["/status", "/claims", "/sessions"])
def test_read_endpoints_reject_malformed_tampered_and_out_of_range_pages(hub, path):
    base, _db = hub
    assert _get(base, path + "?cursor=")[0] == 400
    assert _get(base, path + "?cursor=not-a-signed-cursor")[0] == 400
    assert _get(base, path + "?limit=0")[0] == 400
    assert _get(base, path + "?limit=501")[0] == 400

    status, page = _get(base, path + "?limit=1")
    assert status == 200
    if page["next_cursor"]:
        tampered = page["next_cursor"][:-1] + ("A" if page["next_cursor"][-1] != "A" else "B")
        assert _get(base, f"{path}?limit=1&cursor={tampered}")[0] == 400


@pytest.mark.parametrize(
    ("path", "collection", "fetch"),
    [
        ("/status", "runs", fleet_client.fetch_status),
        ("/claims", "claims", fleet_client.fetch_claims),
        ("/sessions", "sessions", fleet_client.fetch_sessions),
    ],
)
def test_client_reads_follow_all_pages(monkeypatch, path, collection, fetch):
    rows = [{"id": index} for index in range(250)]
    pages = {
        None: {collection: rows[:100], "next_cursor": "cursor-two"},
        "cursor-two": {collection: rows[100:200], "next_cursor": "cursor-three"},
        "cursor-three": {collection: rows[200:], "next_cursor": None},
    }
    requested_cursors = []
    monkeypatch.setattr(fleet_client, "load_fleet_config", lambda: {"hub_url": "http://hub", "token": "fixture"})

    def open_page(request, *, timeout):
        del timeout
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        cursor = query.get("cursor", [None])[0]
        assert urllib.parse.urlsplit(request.full_url).path == path
        assert query.get("all") == ["1"]
        assert query.get("limit") == ["100"]
        requested_cursors.append(cursor)
        return io.BytesIO(json.dumps(pages[cursor]).encode("utf-8"))

    monkeypatch.setattr(fleet_client, "_hub_open", open_page)
    result = fetch(include_all=True)

    assert result == rows
    assert requested_cursors == [None, "cursor-two", "cursor-three"]


def test_client_read_rejects_a_repeated_cursor(monkeypatch):
    calls = []
    monkeypatch.setattr(fleet_client, "load_fleet_config", lambda: {"hub_url": "http://hub", "token": "fixture"})

    def repeated_page(request, *, timeout):
        del timeout
        calls.append(urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query).get("cursor", [None])[0])
        return io.BytesIO(json.dumps({"runs": [], "next_cursor": "repeat-me"}).encode("utf-8"))

    monkeypatch.setattr(fleet_client, "_hub_open", repeated_page)
    with pytest.raises(fleet_client.FleetClientError, match="pagination cursor repeated"):
        fleet_client.fetch_status()
    assert calls == [None, "repeat-me"]
