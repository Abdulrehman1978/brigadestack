from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from brigade import (
    fleet_claim_display,
    fleet_client,
    fleet_client_read_pages,
    fleet_hub,
    fleet_hub_claims,
    fleet_hub_grokbot,
    fleet_hub_sessions,
)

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


def _get(base: str, path: str, *, bearer: str = "fixture-admin-token") -> tuple[int, dict]:
    request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _session(conn, session_id: str, *, repo_identity: str = "example/project") -> None:
    status, _payload = fleet_hub_sessions.handle_session(
        conn,
        {
            "action": "upsert",
            "node_id": NODE,
            "harness": "codex",
            "session_id": session_id,
            "repo_identity": repo_identity,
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


def _grokbot_job(conn, job_id: str, *, repository: str, label: str) -> None:
    fleet_hub_grokbot.ensure_schema(conn)
    stamp = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO grokbot_jobs ("
        "job_id, role, repository, label, task_digest, idempotency_key_hash, state, item_revision, sequence, "
        "created_at, updated_at, queued_at, timeout_seconds, artifact_kind, owner_node, claimed_at, "
        "lease_expires_at, claimant_node, claimant_worker"
        ") VALUES (?, 'builder', ?, ?, ?, ?, 'claimed', 1, 1, ?, ?, ?, 900, 'draft-pr', "
        "'fixture-node', ?, ?, 'fixture-node', 'builder')",
        (
            job_id,
            repository,
            label,
            "a" * 64,
            job_id.encode().hex()[:64].ljust(64, "b"),
            stamp,
            stamp,
            stamp,
            stamp,
            (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        ),
    )
    conn.commit()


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
        assert "next_cursor" not in last
        assert not ({key(row) for row in first[field]} & {key(row) for row in last[field]})


@pytest.mark.parametrize(
    ("path", "expected_keys"),
    [
        ("/status", {"claim_fencing", "runs"}),
        ("/claims", {"claims"}),
        ("/sessions", {"sessions", "nodes_unknown"}),
    ],
)
def test_read_endpoints_omit_cursor_when_no_next_page(hub, path, expected_keys):
    base, _db = hub
    status, payload = _get(base, path)
    assert status == 200
    assert set(payload) == expected_keys


@pytest.mark.parametrize("path", ["/status", "/claims", "/sessions"])
def test_read_endpoints_reject_malformed_tampered_and_out_of_range_pages(hub, path):
    base, _db = hub
    assert _get(base, path + "?cursor=")[0] == 400
    assert _get(base, path + "?cursor=not-a-signed-cursor")[0] == 400
    assert _get(base, path + "?limit=0")[0] == 400
    assert _get(base, path + "?limit=501")[0] == 400

    status, page = _get(base, path + "?limit=1")
    assert status == 200
    if page.get("next_cursor"):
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
        "cursor-three": {collection: rows[200:]},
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


def test_session_cursor_includes_the_full_primary_key(hub):
    base, db = hub
    conn = fleet_hub.open_db(db)
    try:
        _session(conn, "shared-session", repo_identity="example/alpha")
        _session(conn, "shared-session", repo_identity="example/beta")
    finally:
        conn.close()

    status, first = _get(base, "/sessions?all=1&limit=1")
    assert status == 200
    assert first["next_cursor"]
    first_key = tuple(first["sessions"][0][field] for field in ("node_id", "harness", "session_id", "repo_identity"))

    status, second = _get(base, "/sessions?all=1&limit=1&cursor=" + urllib.parse.quote(first["next_cursor"]))
    assert status == 200
    assert len(second["sessions"]) == 1
    second_key = tuple(second["sessions"][0][field] for field in ("node_id", "harness", "session_id", "repo_identity"))
    assert first_key != second_key
    assert second_key[3] != first_key[3]


def test_status_and_claim_ties_at_page_boundary_have_stable_source_keys(hub):
    base, db = hub
    conn = fleet_hub.open_db(db)
    try:
        fleet_hub.store_events(
            conn,
            [
                {
                    "node_id": NODE,
                    "run_id": "shared-run",
                    "harness": harness,
                    "state": "run.started",
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "sequence": 1,
                    "digest": f"digest-{harness}",
                }
                for harness in ("codex", "grokbot")
            ],
        )
        job_id = "grokbot-" + "a" * 24
        target = f"example/project · duplicate [{job_id}]"
        status, _payload = fleet_hub.handle_claim(
            conn, {"action": "acquire", "target": target, "node_id": NODE, "holder": "fixture-holder"}
        )
        assert status == 200
        _grokbot_job(conn, job_id, repository="example/project", label="duplicate")
    finally:
        conn.close()

    status, first = _get(base, "/status?limit=1")
    assert status == 200
    assert first["next_cursor"]
    status, second = _get(base, "/status?limit=1&cursor=" + urllib.parse.quote(first["next_cursor"]))
    assert status == 200
    assert len(first["runs"]) == len(second["runs"]) == 1
    assert (first["runs"][0]["harness"], first["runs"][0]["digest"]) != (
        second["runs"][0]["harness"],
        second["runs"][0]["digest"],
    )

    status, first = _get(base, "/claims?limit=1")
    assert status == 200
    assert first["next_cursor"]
    status, second = _get(base, "/claims?limit=1&cursor=" + urllib.parse.quote(first["next_cursor"]))
    assert status == 200
    assert len(first["claims"]) == len(second["claims"]) == 1
    assert first["claims"][0]["target"] == second["claims"][0]["target"] == target
    assert (first["claims"][0].get("job"), second["claims"][0].get("job")) in {
        (None, job_id),
        (job_id, None),
    }


def test_claim_cursor_accepts_a_maximum_length_target(hub):
    base, db = hub
    long_target = "a" * 1024
    conn = fleet_hub.open_db(db)
    try:
        for target in (long_target, "z-target"):
            status, _payload = fleet_hub.handle_claim(
                conn, {"action": "acquire", "target": target, "node_id": NODE, "holder": f"holder-{target[:1]}"}
            )
            assert status == 200
    finally:
        conn.close()

    status, first = _get(base, "/claims?limit=1")
    assert status == 200
    assert first["claims"][0]["target"] == long_target
    assert len(first["next_cursor"]) > 1024
    status, second = _get(base, "/claims?limit=1&cursor=" + urllib.parse.quote(first["next_cursor"]))
    assert status == 200
    assert [row["target"] for row in second["claims"]] == ["z-target"]


def test_invalid_bearer_is_checked_before_paging_parameters(hub):
    base, _db = hub
    assert _get(base, "/status?limit=0", bearer="fake-token")[0] == 401


def test_claim_page_caps_synthesized_row_scans(hub, monkeypatch):
    base, db = hub
    conn = fleet_hub.open_db(db)
    try:
        for suffix in ("a", "b"):
            _grokbot_job(conn, "grokbot-" + suffix * 24, repository="example/project", label=suffix)
    finally:
        conn.close()
    monkeypatch.setattr(fleet_claim_display, "MAX_SYNTHETIC_CLAIM_SCAN_ROWS", 1)

    status, payload = _get(base, "/claims?limit=1")
    assert status == 503
    assert "synthesized scan cap" in payload["error"]


def test_status_and_claim_pages_apply_seek_and_limit_in_sql(tmp_path):
    conn = fleet_hub.init_db(tmp_path / "paged.db")
    try:
        fleet_hub.store_events(
            conn,
            [
                {
                    "node_id": NODE,
                    "run_id": f"run-{letter}",
                    "state": "run.completed",
                    "ts": "2026-11-28T21:00:00Z",
                    "sequence": 1,
                    "digest": f"digest-{letter}",
                }
                for letter in ("a", "b", "c")
            ],
        )
        statements = []
        conn.set_trace_callback(statements.append)
        fleet_hub.latest_status(
            conn,
            include_all=True,
            limit=2,
            after_key=(NODE, "run-a", "node", "digest-a"),
        )
        assert any(
            "LIMIT 2" in statement and "run_id" in statement and "digest" in statement for statement in statements
        )

        statements.clear()
        for target in ("target-a", "target-b", "target-c"):
            status, _payload = fleet_hub.handle_claim(
                conn, {"action": "acquire", "target": target, "node_id": NODE, "holder": "fixture-holder"}
            )
            assert status == 200
        statements.clear()
        fleet_hub_claims.list_claims_page(
            conn,
            include_all=False,
            after_key=("target-a", "claim", "1"),
            limit=2,
        )
        assert any("target > 'target-a'" in statement and "LIMIT 2" in statement for statement in statements)
    finally:
        conn.close()


def test_client_read_deadline_covers_all_pages_and_is_configurable(monkeypatch):
    calls = []
    clock_values = iter((0.0, 0.0, 31.0))
    monkeypatch.setattr(fleet_client, "load_fleet_config", lambda: {"hub_url": "http://hub", "token": "fixture"})
    monkeypatch.setattr(fleet_client_read_pages.time, "monotonic", lambda: next(clock_values))

    def run_before_deadline(fn, *, timeout):
        calls.append(timeout)
        return fn()

    def open_page(request, *, timeout):
        del timeout
        assert urllib.parse.urlsplit(request.full_url).path == "/status"
        return io.BytesIO(json.dumps({"runs": [], "next_cursor": "next-page"}).encode("utf-8"))

    monkeypatch.setattr(fleet_client, "_run_with_deadline", run_before_deadline)
    monkeypatch.setattr(fleet_client, "_hub_open", open_page)
    with pytest.raises(fleet_client.FleetClientError, match="30-second deadline"):
        fleet_client.fetch_status(total_timeout_seconds=30)
    assert calls == [30]


def test_client_read_deadline_includes_response_body_read(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(fleet_client, "load_fleet_config", lambda: {"hub_url": "http://hub", "token": "fixture"})
    monkeypatch.setattr(fleet_client_read_pages.time, "monotonic", lambda: clock[0])

    class SlowBody:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit: int = -1):
            clock[0] += 31
            return json.dumps({"runs": [], "next_cursor": None}).encode("utf-8")

    monkeypatch.setattr(fleet_client, "_hub_open", lambda *_args, **_kwargs: SlowBody())

    def deadline_runner(fn, *, timeout):
        value = fn()
        if clock[0] - 10 >= timeout:
            raise TimeoutError("elapsed")
        return value

    monkeypatch.setattr(fleet_client, "_run_with_deadline", deadline_runner)
    with pytest.raises(fleet_client.FleetClientError, match="30-second deadline"):
        fleet_client.fetch_status(total_timeout_seconds=30)
