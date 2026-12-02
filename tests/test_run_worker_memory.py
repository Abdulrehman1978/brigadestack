"""Local direct launch and read-only resolver against a disposable native Hub."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import pytest

from brigade import (
    agents,
    fleet_hub,
    fleet_session_bootstrap,
    memory_hub_client as hubc,
    proc,
    run_grant_delivery,
    run_transport,
)
from brigade import run_worker_memory as worker
from brigade.roster import Agent, Roster, load_roster
from brigade.run_transport import Assignment

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux direct worker grants")
SCOPE = "repo:example.test/project/repo"


@pytest.fixture
def disposable(monkeypatch, tmp_path):
    binary = os.environ.get("BRIGADE_2615_HUB_BINARY")
    if not binary:
        pytest.skip("set BRIGADE_2615_HUB_BINARY to the disposable native Hub executable")
    from importlib import import_module

    helper = Path(__file__).resolve().parents[1] / "registry/skills/verify-brigade"
    monkeypatch.syspath_prepend(str(helper))
    contract = import_module("hub_contract")
    state = tmp_path / "hub"
    state.mkdir()
    hub = contract.launch_hub(
        f"{binary} --host {{host}} --port {{port}} --db {{db}} --token-file {{token_file}} --route-mode memory=native",
        brigade=[sys.executable, "-m", "brigade"],
        state_dir=state,
        startup_timeout=30,
        env_overrides={"BRIGADE_HUB_PYTHON": sys.executable},
    )
    try:
        with closing(sqlite3.connect(state / "hub.db")) as db:
            _, token = fleet_hub.add_node(db, "node-test")
            with db:
                db.execute(
                    "UPDATE fleet_policy_revisions SET document=?",
                    (json.dumps({"memory": {"local_worker_reads": {"node-test": {"repositories": [SCOPE[5:]]}}}}),),
                )
                db.execute(
                    "INSERT INTO fleet_route_decisions "
                    "(decision_id,request_key,request_digest,policy_version,policy_digest,origin_node,session_id,"
                    "consumer,repo_identity,selected_machine,selected_seat,reservation_id,document,created_at) "
                    "VALUES ('decision','request','digest',1,'digest','node-test','run:coder',"
                    "'brigade-run',?,'machine','coder','reservation','{}','now')",
                    (SCOPE[5:],),
                )
                db.execute(
                    "INSERT INTO fleet_reservations "
                    "(reservation_id,decision_id,session_id,machine,seat,node_id,origin_node,state,"
                    "expires_at,created_at,updated_at) "
                    "VALUES ('reservation','decision','run:coder','machine','coder','node-test','node-test',"
                    "'active',?,'now','now')",
                    ((datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),),
                )
        monkeypatch.setenv("BRIGADE_FLEET_HUB_URL", hub.url)
        monkeypatch.setenv("BRIGADE_FLEET_NODE_TOKEN", token)
        with tempfile.TemporaryDirectory(dir="/dev/shm") as entry:
            runtime = Path(entry)
            monkeypatch.setattr(run_grant_delivery, "_runtime_path", lambda: runtime)
            yield hub, runtime, state
    finally:
        worker._pending.clear()
        contract.stop_hub(hub)


def _launch(monkeypatch, tmp_path, *, decision=True, runtime=None, body=None, grant_enabled=True):
    def route(*args):
        if decision:
            worker.route_decision.set("decision")
        return None

    if body is None:
        body = f"""
import os
from pathlib import Path
from brigade import run_grant_delivery, run_worker_memory as worker
run_grant_delivery._runtime_path = lambda: Path({str(runtime)!r})
assert not any(k.startswith(("BRIGADE_FLEET_", "BRIGADE_MEMORY_HUB_")) for k in os.environ)
client = worker.worker_client()
assert "matches" in client.call("search", query="needle")
print("worker-ran")
"""
    # Model selection is independent of the grant. This fixture supplies an
    # already-resolved prompt while the real grant client and spawn run below.
    monkeypatch.setattr(fleet_session_bootstrap, "ensure_prompt", lambda prompt, **kwargs: prompt)
    monkeypatch.setattr(agents, "build_argv", lambda *args, **kwargs: [sys.executable, "-c", body])
    monkeypatch.setattr(
        agents,
        "resolve_agent_executable",
        lambda *args, **kwargs: proc.ExecutableIdentity(
            command="python", path=sys.executable, kind="native", runnable=True, detail="synthetic worker"
        ),
    )
    roster = Roster(
        orchestrator="chef",
        agents={
            "chef": Agent(name="chef", cli="codex", role="plan"),
            "coder": Agent(name="coder", cli="codex", role="write"),
        },
        max_workers=1,
        local_worker_memory_grant=grant_enabled,
    )
    return run_transport.dispatch(
        [Assignment(worker="coder", task="synthetic request")],
        roster,
        build_prompt=lambda agent, assignment, **kwargs: assignment.task,
        run_appserver_worker=lambda *args, **kwargs: pytest.fail("unexpected app server"),
        event_writer=lambda *args, **kwargs: None,
        cwd=tmp_path,
        read_only=True,
        direct=True,
        run_id="run",
        remote_transport=route,
    )[0]


def test_direct_worker_uses_path_only_and_cleans_up(disposable, monkeypatch, tmp_path):
    _, runtime, _ = disposable
    result = _launch(monkeypatch, tmp_path, runtime=runtime)
    if not result.ok:
        pytest.fail(f"worker outcome: {result.failure_phase}/{result.failure_kind}")
    assert "worker-ran" in result.text
    assert not list(runtime.iterdir())


def test_direct_worker_refuses_missing_route(monkeypatch, tmp_path):
    result = _launch(monkeypatch, tmp_path, decision=False, body="raise AssertionError('unexpected worker')")
    assert result.failure_kind == "worker-memory-refused"


def test_direct_worker_waits_for_fenced_cleanup(disposable, monkeypatch, tmp_path):
    _, runtime, _ = disposable
    original = hubc.urllib_transport
    lost = {"issue": True, "cleanup": True}

    def fault(url, token, request, timeout):
        action = request.get("action")
        if action == "worker_issue" and lost["issue"]:
            original(url, token, request, timeout)
            lost["issue"] = False
            raise TimeoutError
        if action == "worker_cleanup" and lost["cleanup"]:
            raise TimeoutError
        return original(url, token, request, timeout)

    monkeypatch.setattr(hubc, "urllib_transport", fault)
    for _ in range(2):
        result = _launch(monkeypatch, tmp_path, body="raise AssertionError('unexpected worker')")
        assert result.failure_kind == "worker-memory-refused"
        assert not list(runtime.iterdir())
    lost["cleanup"] = False
    assert _launch(monkeypatch, tmp_path, runtime=runtime).ok


def test_worker_refusal_never_resolves_interactive_credentials(disposable, monkeypatch):
    _, runtime, state = disposable
    with worker.authorize("decision", "run"):
        path = worker.active_path.get()
        assert path is not None
        monkeypatch.setenv(run_grant_delivery.PATH_ENV, str(path))
        assert "matches" in worker.worker_client().call("search", query="needle")
        with closing(sqlite3.connect(state / "hub.db")) as db, db:
            db.execute("UPDATE worker_memory_admissions SET expires_ms=0")
        with pytest.raises(hubc.HubRefusal):
            worker.worker_client().call("search", query="needle")
    with pytest.raises(hubc.HubRefusal):
        worker.worker_client()
    assert not list(runtime.iterdir())


def test_direct_worker_stays_closed_when_hub_is_unavailable(disposable, monkeypatch, tmp_path):
    _, runtime, _ = disposable

    def unavailable(*args, **kwargs):
        raise OSError("disposable endpoint unavailable")

    monkeypatch.setattr(hubc, "urllib_transport", unavailable)
    result = _launch(monkeypatch, tmp_path, body="raise AssertionError('unexpected worker')")
    assert result.failure_kind == "worker-memory-refused"
    assert not list(runtime.iterdir())


def test_worker_credential_is_denied_before_other_hub_routes(disposable):
    from importlib import import_module

    hub, _, _ = disposable
    contract = import_module("hub_contract")
    with worker.authorize("decision", "run"):
        path = worker.active_path.get()
        assert path is not None
        for route in ("/health", "/status", "/claims", "/messages", "/policy", "/events", "/nodes"):
            response = contract.request(hub.url, "GET", route, token=run_grant_delivery.resolve(path))
            assert response.status == 403


def test_direct_worker_off_never_enters_grant_path(monkeypatch, tmp_path):
    def unexpected(*args):
        pytest.fail("disabled grant path was entered")

    monkeypatch.setattr(worker, "authorize", unexpected)
    result = _launch(monkeypatch, tmp_path, decision=False, grant_enabled=False, body="print('standalone-worker')")
    assert result.ok
    assert result.text.strip() == "standalone-worker"


@pytest.mark.parametrize(("setting", "expected"), [("", False), ("false", False), ("true", True), ('"true"', None)])
def test_roster_validates_local_worker_memory_grant(tmp_path, setting, expected):
    roster = tmp_path / "roster.toml"
    opt_in = f"local_worker_memory_grant = {setting}\n" if setting else ""
    roster.write_text(f'{opt_in}orchestrator = "chef"\n[agents.chef]\ncli = "codex"\nrole = "plan"\n')
    if expected is None:
        with pytest.raises(ValueError, match="local_worker_memory_grant must be a boolean"):
            load_roster(roster)
    else:
        assert load_roster(roster).local_worker_memory_grant is expected
