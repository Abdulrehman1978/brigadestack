"""Master roster distribution uses disposable hubs and synthetic enrollment."""

from __future__ import annotations

import json
import os
import shlex
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from brigade import cli, fleet_hub, fleet_master_roster, fleet_master_roster_client as client

ROUTE = "/master-roster"
ADMIN = "fixture-admin"
NODE_ID = "fixture-node"


@pytest.fixture
def hub(tmp_path: Path) -> Iterator[tuple[str, Path, str]]:
    db = tmp_path / "hub.db"
    with closing(fleet_hub.init_db(db)) as conn:
        _, token = fleet_hub.add_node(conn, NODE_ID)
    loopback, _ = socket.getaddrinfo(None, 0, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    with fleet_hub.make_server(loopback, 0, db, ADMIN) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{loopback}:{server.server_port}", db, token
        finally:
            server.shutdown()
            thread.join()


def request(url, token, body=None, *, node=NODE_ID):
    headers = {"X-Brigade-Node-Id": node}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url + ROUTE, data=json.dumps(body).encode() if body is not None else None, headers=headers
    )
    try:
        response = urllib.request.urlopen(req, timeout=3)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        assert response.headers["Cache-Control"] == "no-store"
        return response.code, json.load(response)


def document(revision):
    return {"schema": fleet_master_roster.SCHEMA, "revision": revision, "seats": []}


def submission(revision, expected):
    return {"expected_revision": expected, "document": json.dumps(document(revision))}


def _assert_publish_replay_and_enrolled_read(url, db, token, *, admin=ADMIN):
    assert request(url, None)[0] == 401
    assert request(url, admin)[0] == 403
    assert request(url, token, node="fixture-other")[0] == 403
    assert request(url, token)[0] == 404
    assert request(url, token, submission(1, 0))[0] == 403
    status, published = request(url, admin, submission(1, 0))
    assert status == 200
    assert published["published_by"] == "admin"
    assert published["revision"] == 1
    assert published["sha256"] == fleet_master_roster.parse(document(1))["sha256"]
    assert published["published_at"].endswith("Z")
    assert request(url, admin, submission(1, 0)) == (200, published)
    assert request(url, admin, submission(1, 1))[0] == 409
    assert request(url, admin, submission(2, 0))[0] == 409
    assert request(url, token) == (200, {**published, "node_id": NODE_ID, "document": document(1)})
    assert request(url, admin, submission(2, 1))[0] == 200
    assert request(url, admin, submission(1, 0)) == (200, published)
    assert request(url, token)[1]["revision"] == 2
    with closing(fleet_hub.open_db(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM fleet_master_roster_revisions").fetchone() == (2,)
        fleet_hub.revoke_node(conn, NODE_ID)
    assert request(url, token)[0] == 401


def test_python_hub_publication_and_enrolled_read(hub):
    _assert_publish_replay_and_enrolled_read(*hub)


def test_rust_hub_publication_and_enrolled_read(tmp_path, monkeypatch):
    binary = os.environ.get("BRIGADE_HUB_BINARY")
    if not binary:
        pytest.skip("native Hub executable is selected with BRIGADE_HUB_BINARY")
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "registry/skills/verify-brigade"))
    import hub_contract

    db = tmp_path / "hub.db"
    with closing(fleet_hub.init_db(db)) as conn:
        _, token = fleet_hub.add_node(conn, NODE_ID)
        conn.execute("DROP TABLE fleet_master_roster_revisions")
        conn.commit()
    template = f"{shlex.quote(binary)} --host {{host}} --port {{port}} --db {{db}} --token-file {{token_file}}"
    native = hub_contract.launch_hub(
        template,
        brigade=[sys.executable, "-m", "brigade"],
        state_dir=tmp_path,
        startup_timeout=30,
        env_overrides={"BRIGADE_HUB_PYTHON": sys.executable},
    )
    try:
        _assert_publish_replay_and_enrolled_read(native.url, db, token, admin=native.admin_token)
        logs = native.log.read_text(encoding="utf-8")
        assert "/master-roster" in logs
        assert token not in logs and native.admin_token not in logs
        assert fleet_master_roster.SCHEMA not in logs
    finally:
        hub_contract.stop_hub(native)


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(document(fleet_master_roster.MAX_REVISION + 1)),
        json.dumps(document(True)),
        json.dumps(document(1)) + " " * fleet_master_roster.MAX_DOCUMENT_BYTES,
        '{"schema":"brigade.fleet_master_roster.v1","revision":1,"revision":2,"seats":[]}',
        json.dumps({**document(1), "settings": "fixture-private-field"}),
    ],
)
def test_publication_preserves_document_limits(hub, raw):
    url, _, _ = hub
    assert request(url, ADMIN, {"expected_revision": 0, "document": raw}) == (
        400,
        {"error": "invalid master roster document"},
    )


def test_concurrent_cas_and_changed_replay(hub):
    url, db, _ = hub
    other = document(1)
    other["seats"] = [
        {
            "name": "sample",
            "cli": "codex",
            "model": "fixture-model",
            "purpose": "implementation",
            "fallbacks": [],
            "enabled": True,
        }
    ]
    candidates = [submission(1, 0), {"expected_revision": 0, "document": json.dumps(other)}]
    with ThreadPoolExecutor(2) as workers:
        attempts = list(workers.map(lambda payload: request(url, ADMIN, payload), candidates))
    assert sorted(status for status, _ in attempts) == [200, 409]
    index = next(i for i, (status, _) in enumerate(attempts) if status == 200)
    assert request(url, ADMIN, candidates[index]) == attempts[index]
    assert request(url, ADMIN, candidates[1 - index])[0] == 409
    with closing(fleet_hub.open_db(db)) as conn:
        revision, raw, digest, actor = conn.execute(
            "SELECT revision, document, digest, published_by FROM fleet_master_roster_revisions"
        ).fetchone()
    parsed = fleet_master_roster.parse(candidates[index]["document"])
    assert (revision, raw, digest, actor) == (
        1,
        fleet_master_roster.canonical_document(parsed),
        parsed["sha256"],
        "admin",
    )


def _outage(*args, **kwargs):
    raise TimeoutError


def _cached_client(hub, tmp_path):
    url, _, token = hub
    assert request(url, ADMIN, submission(1, 0))[0] == 200
    path = tmp_path / "private-cache"
    first = client.fetch(url, NODE_ID, token, cache_dir=path)
    assert (first.source, first.cache_age_seconds) == ("hub", 0)
    assert first.roster["revision"] == 1
    return path


def test_cache_replacement_outage_and_scope(hub, tmp_path, monkeypatch):
    url, _, token = hub
    path = _cached_client(hub, tmp_path)
    [file] = path.glob("*.json")
    original = file.stat()
    assert request(url, ADMIN, submission(2, 1))[0] == 200
    second = client.fetch(url, NODE_ID, token, cache_dir=path)
    assert (second.source, second.roster["revision"]) == ("hub", 2)
    assert not os.path.samestat(file.stat(), original)
    assert token.encode() not in file.read_bytes()
    monkeypatch.setattr(client, "_exchange", _outage)
    fallback = client.fetch(url, NODE_ID, token, cache_dir=path)
    assert (fallback.source, fallback.roster["revision"], fallback.cache_age_seconds) == ("cache", 2, 0)
    assert client.fetch(url + "/other-hub", NODE_ID, token, cache_dir=path).source == "local"
    assert client.fetch(url, "fixture-other", token, cache_dir=path).source == "local"
    assert client.fetch(url, NODE_ID, "fixture-other-enrollment", cache_dir=path).source == "local"
    assert client.fetch(url, NODE_ID, token, cache_dir=tmp_path / "cold").source == "local"


def test_revocation_invalidates_cache_before_an_outage(hub, tmp_path, monkeypatch):
    url, db, token = hub
    path = _cached_client(hub, tmp_path)
    with closing(fleet_hub.open_db(db)) as conn:
        fleet_hub.revoke_node(conn, NODE_ID)
    result = client.fetch(url, NODE_ID, token, cache_dir=path)
    assert (result.source, result.reason) == ("local", "authorization-refused")
    assert not list(path.glob("*.json"))
    monkeypatch.setattr(client, "_exchange", _outage)
    assert client.fetch(url, NODE_ID, token, cache_dir=path).source == "local"


def test_stale_and_corrupt_cache_leave_local_roster_usable(hub, tmp_path, monkeypatch):
    url, _, token = hub
    path = _cached_client(hub, tmp_path)
    monkeypatch.setattr(client, "_exchange", _outage)
    now = datetime.now(timezone.utc)

    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(seconds=client.CACHE_TTL_SECONDS + 1)

    with monkeypatch.context() as patch:
        patch.setattr(client, "datetime", Future)
        assert client.fetch(url, NODE_ID, token, cache_dir=path).source == "local"
    [file] = path.glob("*.json")
    data = file.read_bytes()
    file.write_bytes(data.replace(b'"revision":1', b'"revision":2'))
    assert client.fetch(url, NODE_ID, token, cache_dir=path).source == "local"


@pytest.mark.parametrize("refusal", ["invalid", "tls", "rollback", "wrong-digest", "wrong-identity"])
def test_non_outage_refusals_do_not_use_cache(hub, tmp_path, monkeypatch, refusal):
    url, _, token = hub
    path = _cached_client(hub, tmp_path)
    assert request(url, ADMIN, submission(2, 1))[0] == 200
    client.fetch(url, NODE_ID, token, cache_dir=path)
    _, envelope = request(url, token)

    def respond(*args, **kwargs):
        if refusal == "tls":
            raise urllib.error.URLError(ssl.SSLCertVerificationError())
        if refusal == "rollback":
            return {
                **envelope,
                "revision": 1,
                "document": document(1),
                "sha256": fleet_master_roster.parse(document(1))["sha256"],
            }
        if refusal == "wrong-digest":
            return {**envelope, "sha256": "fixture-digest"}
        if refusal == "wrong-identity":
            return {**envelope, "node_id": "fixture-other"}
        return {"document": []}

    monkeypatch.setattr(client, "_exchange", respond)
    assert client.fetch(url, NODE_ID, token, cache_dir=path).source == "local"


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem identity and mode fixture")
@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "file-mode", "directory-mode", "ancestor-mode", "fifo"])
def test_unsafe_cache_neither_updates_nor_serves(hub, tmp_path, monkeypatch, unsafe):
    url, _, token = hub
    ancestor = tmp_path / "ancestor"
    path = _cached_client(hub, ancestor)
    [file] = path.glob("*.json")
    if unsafe in {"symlink", "hardlink"}:
        target = ancestor / "fixture-target"
        file.rename(target)
        if unsafe == "symlink":
            file.symlink_to(target)
        else:
            os.link(target, file)
    elif unsafe == "file-mode":
        file.chmod(0o644)
    elif unsafe == "directory-mode":
        path.chmod(0o755)
    elif unsafe == "ancestor-mode":
        ancestor.chmod(0o777)
    else:
        file.unlink()
        os.mkfifo(file, 0o600)
    result = client.fetch(url, NODE_ID, token, cache_dir=path)
    assert (result.source, result.reason) == ("hub", "cache-unavailable")
    monkeypatch.setattr(client, "_exchange", _outage)
    assert client.fetch(url, NODE_ID, token, cache_dir=path).source == "local"


def test_fleet_roster_publish_and_fetch_cli(hub, tmp_path, monkeypatch, capsys):
    from brigade import fleet_client

    url, _, token = hub
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(document(fleet_master_roster.MAX_REVISION)), encoding="utf-8")
    monkeypatch.setenv("BRIGADE_HOME", str(tmp_path))
    monkeypatch.setenv("BRIGADE_FLEET_HUB_URL", url)
    monkeypatch.setenv("BRIGADE_FLEET_TOKEN", ADMIN)
    monkeypatch.setenv("BRIGADE_FLEET_NODE_TOKEN", token)
    monkeypatch.setattr(fleet_client, "resolve_node_id", lambda: NODE_ID)
    assert cli.main(["fleet", "roster", "publish", "--file", str(path), "--expect-revision", "0", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == fleet_master_roster.MAX_REVISION
    assert cli.main(["fleet", "roster", "fetch", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "hub"
    assert output["roster"]["document"] == document(fleet_master_roster.MAX_REVISION)
    monkeypatch.delenv("BRIGADE_FLEET_NODE_TOKEN")
    assert cli.main(["fleet", "roster", "fetch", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["source"] == "local"


@pytest.mark.parametrize(
    "status, source",
    [
        (401, "local"),
        (403, "local"),
        (404, "local"),
        (429, "local"),
        (500, "local"),
        (502, "cache"),
        (503, "cache"),
        (504, "cache"),
    ],
)
def test_http_status_controls_cache_authority(hub, tmp_path, monkeypatch, status, source):
    url, _, token = hub
    path = _cached_client(hub, tmp_path)

    def respond(*args, **kwargs):
        raise urllib.error.HTTPError(url, status, "", None, None)

    monkeypatch.setattr(client, "_exchange", respond)
    assert client.fetch(url, NODE_ID, token, cache_dir=path).source == source
    assert bool(list(path.glob("*.json"))) == (status not in {401, 403, 404})
