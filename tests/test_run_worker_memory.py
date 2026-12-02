"""Local direct launch and read-only resolver against a disposable native Hub."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import pytest

from brigade import (
    agents,
    fleet_client_policy,
    fleet_hub,
    fleet_hub_policy,
    fleet_policy,
    fleet_t3_transport,
    fleet_session_bootstrap,
    memory_hub_client as hubc,
    proc,
    run_grant_delivery,
    run_transport,
)
from brigade import run_worker_memory as worker
from brigade.roster import Agent, Roster, load_roster
from brigade.run_transport import Assignment
from tests.test_fleet_routing import _observe, _t3_health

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
    with closing(fleet_hub.init_db(state / "hub.db")) as db:
        _, token = fleet_hub.add_node(db, "node-test")
        document = {
            "schema": fleet_policy.POLICY_SCHEMA,
            "defaults": {"roles": {"impl": "coder"}},
            "consumers": {"brigade-run": {}},
            "routing": {
                "enabled": True,
                "workload_requirements": {"development": {"os": "linux"}},
            },
            "machines": {"machine": {"os": "linux", "node_id": "node-test", "concurrency": 1}},
            "seats": {"coder": {"provider": "openai", "model": "synthetic"}},
            "memory": {"local_worker_reads": {"node-test": {"repositories": [SCOPE[5:]]}}},
        }
        fleet_hub_policy.save_policy(db, document, expected_version=1, actor="operator", reason="test")
        _observe(db, "node-test", load=0.0, usable_seats=["coder"])
        _t3_health(db, "node-test")
    hub = contract.launch_hub(
        f"{binary} --host {{host}} --port {{port}} --db {{db}} --token-file {{token_file}} --route-mode memory=native",
        brigade=[sys.executable, "-m", "brigade"],
        state_dir=state,
        startup_timeout=30,
        env_overrides={"BRIGADE_HUB_PYTHON": sys.executable},
    )
    try:
        monkeypatch.setenv("BRIGADE_FLEET_HUB_URL", hub.url)
        monkeypatch.setenv("BRIGADE_FLEET_NODE_TOKEN", token)
        with tempfile.TemporaryDirectory(dir="/dev/shm") as entry:
            runtime = Path(entry)
            monkeypatch.setattr(run_grant_delivery, "_runtime_path", lambda: runtime)
            route = fleet_t3_transport.SourceTransport(
                cwd=tmp_path,
                run_id="run",
                repo_identity=SCOPE[5:],
                node_id="node-test",
                document=document,
                policy_client=fleet_client_policy,
                client=fleet_t3_transport.T3FleetClient(),
            )
            yield hub, runtime, state, route
    finally:
        worker._pending.clear()
        contract.stop_hub(hub)


def _launch(
    monkeypatch,
    tmp_path,
    *,
    route=None,
    runtime=None,
    body=None,
    grant_enabled=True,
    attempt=1,
    seat="coder",
    expect_spawn=True,
):

    if body is None:
        body = f"""
import os
from pathlib import Path
from brigade import run_grant_delivery, run_worker_memory as worker
run_grant_delivery._runtime_path = lambda: Path({str(runtime)!r})
assert not any(k.startswith(("BRIGADE_FLEET_", "BRIGADE_MEMORY_HUB_")) for k in os.environ)
client = worker.worker_client()
if "matches" not in client.call("search", query="needle"):
    raise SystemExit(1)
print("worker-ran")
"""
    # Model selection is independent of the grant. This fixture supplies an
    # already-resolved prompt while the real grant client and spawn run below.
    monkeypatch.setattr(fleet_session_bootstrap, "ensure_prompt", lambda prompt, **kwargs: prompt)
    marker = tmp_path / f"spawn-{attempt}"
    launched_body = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + body
    monkeypatch.setattr(agents, "build_argv", lambda *args, **kwargs: [sys.executable, "-c", launched_body])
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
            seat: Agent(name=seat, cli="codex", role="write"),
        },
        max_workers=1,
        local_worker_memory_grant=grant_enabled,
    )
    result = run_transport.dispatch(
        [Assignment(worker=seat, task="synthetic request")],
        roster,
        build_prompt=lambda agent, assignment, **kwargs: assignment.task,
        run_appserver_worker=lambda *args, **kwargs: pytest.fail("unexpected app server"),
        event_writer=lambda *args, **kwargs: None,
        cwd=tmp_path,
        read_only=True,
        direct=True,
        run_id="run",
        remote_transport=route,
        on_dispatch_requested=lambda agent: attempt,
    )[0]
    if marker.exists() is not expect_spawn:
        pytest.fail(f"worker spawn disagreed with expectation on attempt {attempt} (expected {expect_spawn})")
    return result


def test_direct_worker_uses_path_only_and_cleans_up(disposable, monkeypatch, tmp_path):
    _, runtime, _, route = disposable
    result = _launch(monkeypatch, tmp_path, runtime=runtime, route=route)
    if not result.ok:
        pytest.fail(f"worker outcome: {result.failure_phase}/{result.failure_kind}")
    if "worker-ran" not in result.text:
        pytest.fail("worker completion marker absent")
    assert not list(runtime.iterdir())


def test_direct_worker_refuses_missing_route(monkeypatch, tmp_path):
    result = _launch(monkeypatch, tmp_path, expect_spawn=False, body="raise SystemExit(4)")
    assert result.failure_kind == "worker-memory-refused"


@pytest.mark.parametrize("lost_action", ["worker_admit", "worker_issue"])
def test_direct_worker_waits_for_fenced_cleanup(disposable, monkeypatch, tmp_path, lost_action):
    _, runtime, _, route = disposable
    original = hubc.urllib_transport
    lost = {"issue": True, "cleanup": True}

    def fault(url, token, request, timeout):
        action = request.get("action")
        if action == lost_action and lost["issue"]:
            status, _ = original(url, token, request, timeout)
            if status != 201:
                pytest.fail("Hub did not commit the operation before reply loss")
            lost["issue"] = False
            from http.client import IncompleteRead

            raise IncompleteRead(b"")
        if action == "worker_cleanup" and lost["cleanup"]:
            raise TimeoutError
        return original(url, token, request, timeout)

    monkeypatch.setattr(hubc, "urllib_transport", fault)
    for attempt in (1, 2):
        result = _launch(
            monkeypatch, tmp_path, route=route, attempt=attempt, expect_spawn=False, body="raise SystemExit(4)"
        )
        assert result.failure_kind == "worker-memory-refused"
        assert not list(runtime.iterdir())
    lost["cleanup"] = False
    result = _launch(monkeypatch, tmp_path, runtime=runtime, route=route, attempt=3)
    if not result.ok:
        pytest.fail("fresh authenticated dispatch did not run")


def test_worker_refusal_never_resolves_interactive_credentials(disposable, monkeypatch):
    _, runtime, state, route = disposable
    resolution = route.resolve("coder", dispatch_attempt=1)
    with worker.authorize(resolution.decision_id, "run", "coder", 1):
        path = worker.active_path.get()
        assert path is not None
        monkeypatch.setenv(run_grant_delivery.PATH_ENV, str(path))
        if "matches" not in worker.worker_client().call("search", query="needle"):
            pytest.fail("worker search did not return a match list")
        with closing(sqlite3.connect(state / "hub.db")) as db, db:
            db.execute("UPDATE worker_memory_admissions SET expires_ms=0")
        with pytest.raises(hubc.HubRefusal):
            worker.worker_client().call("search", query="needle")
    with pytest.raises(hubc.HubRefusal):
        worker.worker_client()
    assert not list(runtime.iterdir())


def test_direct_worker_stays_closed_when_hub_is_unavailable(disposable, monkeypatch, tmp_path):
    _, runtime, _, route = disposable

    def unavailable(*args, **kwargs):
        raise OSError("disposable endpoint unavailable")

    monkeypatch.setattr(hubc, "urllib_transport", unavailable)
    result = _launch(monkeypatch, tmp_path, route=route, expect_spawn=False, body="raise SystemExit(4)")
    assert result.failure_kind == "worker-memory-refused"
    assert not list(runtime.iterdir())


def test_worker_credential_is_denied_before_other_hub_routes(disposable):
    from importlib import import_module

    hub, _, _, route = disposable
    contract = import_module("hub_contract")
    resolution = route.resolve("coder", dispatch_attempt=1)
    with worker.authorize(resolution.decision_id, "run", "coder", 1):
        path = worker.active_path.get()
        assert path is not None
        for route in ("/health", "/status", "/claims", "/messages", "/policy", "/events", "/nodes"):
            response = contract.request(hub.url, "GET", route, token=run_grant_delivery.resolve(path))
            assert response.status == 403


def test_direct_worker_off_never_enters_grant_path(monkeypatch, tmp_path):
    def unexpected(*args):
        pytest.fail("disabled grant path was entered")

    monkeypatch.setattr(worker, "authorize", unexpected)
    result = _launch(monkeypatch, tmp_path, grant_enabled=False, body="print('standalone-worker')")
    assert result.ok
    if result.text.strip() != "standalone-worker":
        pytest.fail("standalone worker completion marker absent")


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


def test_local_route_refuses_hub_selected_seat_substitution(disposable, monkeypatch, tmp_path):
    _, runtime, _, route = disposable
    result = _launch(monkeypatch, tmp_path, route=route, runtime=runtime, seat="other", expect_spawn=False)
    if result.failure_kind != "worker-memory-refused":
        pytest.fail("a different seat escaped the local grant gate")


def test_delivery_cleanup_failure_fences_fresh_dispatch(disposable, monkeypatch, tmp_path):
    _, runtime, state, route = disposable
    unlink = os.unlink
    refuse_once = True

    def fail_grant_unlink(path, *args, **kwargs):
        if refuse_once and path == "grant":
            raise PermissionError("synthetic grant cleanup failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", fail_grant_unlink)
    result = _launch(monkeypatch, tmp_path, route=route, body="print('first-worker')")
    if result.failure_kind != "worker-memory-refused":
        pytest.fail("local cleanup failure did not produce a typed refusal")
    result = _launch(monkeypatch, tmp_path, route=route, attempt=2, expect_spawn=False, body="raise SystemExit(4)")
    if result.failure_kind != "worker-memory-refused":
        pytest.fail("unclean delivery did not fence a retry")
    with closing(sqlite3.connect(state / "hub.db")) as db:
        outstanding, total = db.execute(
            "SELECT count(*) FILTER (WHERE ended_ms IS NULL), count(*) FROM worker_memory_admissions"
        ).fetchone()
        assert outstanding == 0
        assert total == 1
    refuse_once = False
    result = _launch(monkeypatch, tmp_path, route=route, attempt=3, runtime=runtime)
    if not result.ok:
        pytest.fail("authenticated dispatch remained blocked after cleanup")
    assert not list(runtime.iterdir())
