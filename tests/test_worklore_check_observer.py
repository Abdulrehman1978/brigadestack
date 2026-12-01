"""Revision-bound check evidence through a disposable Hub and simulated GitHub."""

import json
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from brigade import fleet_hub, worklore_edges, worklore_store as store
from brigade.github_read_ledger import BudgetLedger
from brigade.github_reader import CommandResult, GitHubReader
from brigade.worklore_check_observer import ExpectedCheck, current_comparison, observe
from tests.test_fleet_cloud import ADMIN_TOKEN, _hub, _request

REPO = "example/widget"
HEAD = "a" * 40
TREE = "b" * 40
BASE = "c" * 40
BLOB = "d" * 40
INTEGRATION = "e" * 40
WORKFLOW = ".github/workflows/ci.yml"
POLICY = {"ci-gate": ExpectedCheck(app_id=100, workflow_id=12, path=WORKFLOW, blob=BLOB)}


def pull(number, *, head=HEAD, merged=False):
    return {
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "number": number,
        "state": "closed" if merged else "open",
        "merged": merged,
        "merge_commit_sha": INTEGRATION if merged else None,
        "head": {"sha": head},
        "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
    }


def fixture_responses():
    return {
        "/pulls/10": pull(10),
        f"/git/commits/{HEAD}": {"sha": HEAD, "tree": {"sha": TREE}},
        "/branches/main": {"name": "main", "protected": True},
        "/rules/branches/main": [],
        "/branches/main/protection/required_status_checks": {
            "checks": [{"context": "ci-gate", "app_id": 100}],
            "contexts": ["ci-gate"],
        },
        f"/commits/{HEAD}/check-runs": {
            "total_count": 1,
            "check_runs": [
                {
                    "id": 15,
                    "name": "ci-gate",
                    "head_sha": HEAD,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"id": 100, "slug": "github-actions"},
                    "check_suite": {"id": 16},
                    "details_url": f"https://github.com/{REPO}/actions/runs/13/job/14",
                }
            ],
        },
        f"/commits/{HEAD}/statuses": [],
        "/actions/runs/13": {
            "id": 13,
            "run_attempt": 2,
            "workflow_id": 12,
            "check_suite_id": 16,
            "path": WORKFLOW,
            "head_sha": HEAD,
            "repository": {"full_name": REPO},
            "event": "pull_request",
            "status": "completed",
            "pull_requests": [{"number": 10, "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}],
        },
        "/actions/runs/13/attempts/2/jobs": {
            "total_count": 1,
            "jobs": [
                {
                    "id": 14,
                    "run_id": 13,
                    "head_sha": HEAD,
                    "status": "completed",
                    "conclusion": "success",
                    "name": "ci-gate",
                    "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/15",
                }
            ],
        },
        f"/contents/{WORKFLOW}": {"type": "file", "sha": BLOB},
        "/pulls/9": pull(9, merged=True),
        f"/compare/{INTEGRATION}...{HEAD}": {
            "status": "ahead",
            "merge_base_commit": {"sha": INTEGRATION},
        },
    }


class SimulatedGitHub:
    def __init__(self, path):
        self.responses = fixture_responses()
        self.calls = []
        self.reader = GitHubReader(REPO, visibility="unknown", runner=self, ledger=BudgetLedger(path))

    def __call__(self, argv, *, env, max_bytes, timeout):
        assert env["OCTOPOOL_FRESH"] == "1"
        parsed = urlsplit(argv[argv.index("--include") + 1])
        path = parsed.path.removeprefix(f"/repos/{REPO}")
        query = parse_qs(parsed.query)
        self.calls.append((path, query))
        response = self.responses[path]
        if callable(response):
            response = response()
        status, body, headers = (
            response
            if isinstance(response, tuple) and len(response) == 3
            else ((*response, {}) if isinstance(response, tuple) else (200, response, {}))
        )
        header_text = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        wire = f"HTTP/2.0 {status} Fixture\r\n{header_text}\r\n"
        return CommandResult(0, wire.encode() + json.dumps(body).encode())


def add_pr(conn, item, number):
    store.add_link(
        conn,
        item["work_id"],
        {"link_type": "url", "external_key": f"https://github.com/{REPO}/pull/{number}"},
        actor_id="admin",
    )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIGADE_WORKLORE_ENABLED", "1")
    with _hub(tmp_path) as hub:
        with closing(fleet_hub.open_db(hub[2])) as conn:
            node, token = fleet_hub.add_node(conn, "holder", "fixture")
            operator, operator_token = fleet_hub.add_node(conn, "observer", "fixture")
            monkeypatch.setenv("BRIGADE_WORKLORE_OPERATOR_NODES", operator["node_id"])
            item = store.create_item(conn, {"title": "Candidate", "kind": "repo"}, actor_id="admin")
            add_pr(conn, item, 10)
        path = f"/work/items/{item['work_id']}"
        holder = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        offer = {
            "action": "offer",
            "target_node": node["node_id"],
            "authorization_ref": "test-authority",
            "exclusions": [],
            "attempt_budget": {"cap": 3, "source_ref": "test-budget"},
        }
        assert (
            _request(
                hub,
                "POST",
                path + "/ownership",
                token=ADMIN_TOKEN,
                body=offer,
                extra_headers={"If-Match": "0", "Idempotency-Key": "offer"},
            )[0]
            == 200
        )
        assert (
            _request(
                hub,
                "POST",
                path + "/ownership",
                token=token,
                body={"action": "accept", "generation": 0},
                extra_headers={"If-Match": "1", "Idempotency-Key": "accept", "X-Worklore-Holder": holder},
            )[0]
            == 200
        )
        yield hub, path + "/required-checks", SimulatedGitHub(tmp_path / "budget.db"), token, operator_token, holder


def read(hub, path, token=ADMIN_TOKEN):
    status, result = _request(hub, "GET", path, token=token)
    assert status == 200, result
    return result


def submit(hub, path, payload, *, token=ADMIN_TOKEN, key="observe", holder=None):
    headers = {"Idempotency-Key": key}
    if holder:
        headers["X-Worklore-Holder"] = holder
    return _request(hub, "POST", path, token=token, body=payload, extra_headers=headers)


def collect(hub, path, github):
    return observe(github.reader, read(hub, path)["binding"], POLICY)


def compare_now(hub, path, github, *, token=ADMIN_TOKEN):
    evidence = read(hub, path)
    payload = current_comparison(github.reader, evidence)
    status, result = _request(hub, "POST", path + "/compare", token=token, body=payload)
    assert status == 200, result
    return result


def test_matching_evidence_requires_operator_and_replay_writes_one_event(setup):
    hub, path, github, holder_token, operator_token, holder = setup
    payload = collect(hub, path, github)
    assert read(hub, path)["state"] == "waiting"
    assert compare_now(hub, path, github)["state"] == "waiting"
    assert submit(hub, path, payload, token=holder_token, holder=holder)[0] == 403
    status, view = submit(hub, path, payload, token=operator_token)
    assert status == 200, view
    assert view["state"] == "waiting"
    assert view["waiting_reason"] == "current-comparison-required"
    assert compare_now(hub, path, github, token=operator_token)["state"] == "green"
    assert view["subject"] == {
        "repository": REPO,
        "pr_number": 10,
        "target_branch": "main",
        "target_base_sha": BASE,
        "head_sha": HEAD,
        "pr_head_tree_sha": TREE,
        "predecessors": [],
    }
    assert view["checks"][0]["context"] == "ci-gate"
    assert submit(hub, path, payload, token=operator_token) == (200, view)
    history = read(hub, path.removesuffix("/required-checks") + "/events")["events"]
    assert sum(event["event_type"] == "required-checks-observed" for event in history) == 1


def test_pr_head_tree_is_distinct_from_trustworthy_actions_merge_tree(setup):
    hub, path, github, *_ = setup
    merge_sha, merge_tree = "1" * 40, "2" * 40
    check = github.responses[f"/commits/{HEAD}/check-runs"]["check_runs"][0]
    check["head_sha"] = merge_sha
    run = github.responses["/actions/runs/13"]
    run["head_sha"] = merge_sha
    run["path"] = f"{WORKFLOW}@refs/pull/10/merge"
    github.responses["/actions/runs/13/attempts/2/jobs"]["jobs"][0]["head_sha"] = merge_sha
    github.responses[f"/git/commits/{merge_sha}"] = {
        "sha": merge_sha,
        "tree": {"sha": merge_tree},
        "parents": [{"sha": BASE}, {"sha": HEAD}],
    }

    _, recorded = submit(hub, path, collect(hub, path, github))
    assert recorded["subject"]["pr_head_tree_sha"] == TREE
    assert recorded["checks"][0]["actions_commit_sha"] == merge_sha
    assert recorded["checks"][0]["actions_tree_sha"] == merge_tree
    assert compare_now(hub, path, github)["state"] == "green"


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "app",
        "workflow",
        "blob",
        "attempt",
        "check-head",
        "pending",
        "failure",
        "rules",
        "unavailable",
        "stale",
        "incomplete",
        "pagination",
        "status-collision",
        "tree",
        "head-changed-during-read",
    ],
)
def test_uncertain_evidence_waits(setup, problem):
    hub, path, github, *_ = setup
    raw = github.responses
    checks = raw[f"/commits/{HEAD}/check-runs"]
    check = checks["check_runs"][0]
    if problem == "missing":
        checks.update(total_count=0, check_runs=[])
    elif problem == "app":
        check["app"]["id"] = 999
    elif problem == "workflow":
        raw["/actions/runs/13"]["workflow_id"] = 42
    elif problem == "blob":
        raw[f"/contents/{WORKFLOW}"]["sha"] = "f" * 40
    elif problem == "attempt":
        raw["/actions/runs/13/attempts/2/jobs"]["jobs"][0]["check_run_url"] += "0"
    elif problem == "check-head":
        check["head_sha"] = "f" * 40
    elif problem == "pending":
        check.update(status="in_progress", conclusion=None)
    elif problem == "failure":
        check["conclusion"] = "failure"
    elif problem == "rules":
        raw["/rules/branches/main"] = [{"type": "unrecognized"}]
    elif problem == "unavailable":
        raw["/branches/main/protection/required_status_checks"] = (403, {})
    elif problem == "stale":
        raw["/pulls/10"] = (304, {})
    elif problem == "incomplete":
        checks["total_count"] = 2
    elif problem == "pagination":
        raw[f"/commits/{HEAD}/check-runs"] = (200, checks, {"Link": "<https://example.com/next>; rel=next"})
    elif problem == "status-collision":
        raw[f"/commits/{HEAD}/statuses"] = [{"state": "success", "context": "ci-gate"}]
    elif problem == "tree":
        raw[f"/git/commits/{HEAD}"]["tree"] = {}
    else:
        pulls = iter([pull(10), pull(10, head="f" * 40)])
        raw["/pulls/10"] = lambda: next(pulls)
    status, view = submit(hub, path, collect(hub, path, github))
    assert status == 200, view
    assert view["state"] == "waiting"
    assert view["checks"] == []


def test_changed_head_or_predecessor_leaves_old_green_as_history(setup):
    hub, path, github, *_ = setup
    work_id = path.split("/")[-2]
    with closing(fleet_hub.open_db(hub[2])) as conn:
        predecessor = store.create_item(conn, {"title": "Predecessor", "kind": "repo"}, actor_id="admin")
        add_pr(conn, predecessor, 9)
        edge, _ = worklore_edges.add_edge(
            conn,
            {
                "source": predecessor["work_id"],
                "target": work_id,
                "type": "blocks",
            },
        )
    original = collect(hub, path, github)
    status, view = submit(hub, path, original)
    assert status == 200, view
    assert view["state"] == "waiting"
    assert compare_now(hub, path, github)["state"] == "green"
    assert view["subject"]["predecessors"][0]["merge_sha"] == INTEGRATION

    with closing(fleet_hub.open_db(hub[2])) as conn:
        worklore_edges.remove_edge(conn, edge["id"])
        worklore_edges.add_edge(
            conn,
            {
                "source": predecessor["work_id"],
                "target": work_id,
                "type": "blocks",
            },
        )
    assert read(hub, path)["state"] == "waiting"
    assert submit(hub, path, original)[1]["state"] == "waiting"

    github.responses["/pulls/9"]["merged"] = False
    assert submit(hub, path, collect(hub, path, github), key="predecessor-wait")[1]["state"] == "waiting"
    github.responses["/pulls/9"]["merged"] = True
    assert submit(hub, path, collect(hub, path, github), key="new-green")[1]["state"] == "waiting"
    assert compare_now(hub, path, github)["state"] == "green"

    new_head = "f" * 40
    github.responses["/pulls/10"] = pull(10, head=new_head)
    github.responses[f"/git/commits/{new_head}"] = {"sha": new_head, "tree": {"sha": TREE}}
    github.responses[f"/compare/{INTEGRATION}...{new_head}"] = (404, {})
    assert submit(hub, path, collect(hub, path, github), key="new-head")[1]["state"] == "waiting"
    assert submit(hub, path, original)[1]["state"] == "waiting"
    history = read(hub, path.removesuffix("/required-checks") + "/events")["events"]
    assert sum(event["event_type"] == "required-checks-observed" for event in history) == 4


@pytest.mark.parametrize("change", ["push", "retarget", "base-advance"])
def test_candidate_change_after_delivery_fails_point_of_use_without_worklore_write(setup, change):
    hub, path, github, *_ = setup
    submit(hub, path, collect(hub, path, github))
    before = read(hub, path.removesuffix("/required-checks"))["item"]["version"]
    if change == "push":
        new_head = "f" * 40
        github.responses["/pulls/10"] = pull(10, head=new_head)
        github.responses[f"/git/commits/{new_head}"] = {"sha": new_head, "tree": {"sha": "3" * 40}}
    else:
        changed = pull(10)
        if change == "retarget":
            changed["base"]["ref"] = "release"
        else:
            changed["base"]["sha"] = "f" * 40
        github.responses["/pulls/10"] = changed
    assert compare_now(hub, path, github)["state"] == "waiting"
    assert read(hub, path.removesuffix("/required-checks"))["item"]["version"] == before


def test_worklore_race_after_revalidation_fails_hub_comparison(setup):
    hub, path, github, *_ = setup
    submit(hub, path, collect(hub, path, github))
    comparison = current_comparison(github.reader, read(hub, path))
    item_path = path.removesuffix("/required-checks")
    version = read(hub, item_path)["item"]["version"]
    assert (
        _request(
            hub,
            "PATCH",
            item_path,
            token=ADMIN_TOKEN,
            body={"title": "Changed inside the race fixture"},
            extra_headers={"If-Match": str(version)},
        )[0]
        == 200
    )
    status, verdict = _request(hub, "POST", path + "/compare", token=ADMIN_TOKEN, body=comparison)
    assert status == 200
    assert verdict["state"] == "waiting"


@pytest.mark.parametrize("change", ["item", "holder", "observation"])
def test_compare_and_swap_rejects_stale_worklore_state(setup, change):
    hub, path, github, token, _, holder = setup
    payload = collect(hub, path, github)
    item_path = path.removesuffix("/required-checks")
    if change == "item":
        version = read(hub, item_path)["item"]["version"]
        assert (
            _request(
                hub,
                "PATCH",
                item_path,
                token=ADMIN_TOKEN,
                body={"title": "Renamed"},
                extra_headers={"If-Match": str(version)},
            )[0]
            == 200
        )
    elif change == "holder":
        assert (
            _request(
                hub,
                "POST",
                item_path + "/ownership",
                token=token,
                body={"action": "release", "generation": 1},
                extra_headers={"If-Match": "2", "Idempotency-Key": "release", "X-Worklore-Holder": holder},
            )[0]
            == 200
        )
    else:
        assert submit(hub, path, payload, key="first")[0] == 200
    status, response = submit(hub, path, payload)
    assert status == 409 and response["code"] == "version-conflict"


def test_old_observation_cannot_be_recorded_as_green(setup):
    hub, path, github, *_ = setup
    payload = collect(hub, path, github)
    payload["observed_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat()
    status, response = submit(hub, path, payload)
    assert status == 409 and response["code"] == "version-conflict"
    assert read(hub, path)["state"] == "waiting"


def test_observation_waits_for_replaced_integration_in_candidate_ancestry(setup):
    hub, path, github, *_ = setup
    with closing(fleet_hub.open_db(hub[2])) as conn:
        predecessor = store.create_item(conn, {"title": "Predecessor", "kind": "repo"}, actor_id="admin")
        add_pr(conn, predecessor, 9)
        worklore_edges.add_edge(
            conn,
            {
                "source": predecessor["work_id"],
                "target": path.split("/")[-2],
                "type": "blocks",
            },
        )
    assert submit(hub, path, collect(hub, path, github))[1]["state"] == "waiting"
    assert compare_now(hub, path, github)["state"] == "green"
    replacement = "f" * 40
    github.responses["/pulls/9"]["merge_commit_sha"] = replacement
    github.responses[f"/compare/{replacement}...{HEAD}"] = {
        "status": "ahead",
        "merge_base_commit": {"sha": replacement},
    }
    assert compare_now(hub, path, github)["state"] == "waiting"
    github.responses[f"/compare/{replacement}...{HEAD}"] = {
        "status": "diverged",
        "merge_base_commit": {"sha": INTEGRATION},
    }
    status, view = submit(hub, path, collect(hub, path, github), key="replacement")
    assert status == 200, view
    assert view["waiting_reason"] == "predecessor-unavailable"
    assert read(hub, path)["checks"] == []


def test_existing_client_runs_observer_as_configured_operator(setup, monkeypatch):
    from brigade import worklore_client

    hub, path, github, _, operator_token, _ = setup
    work_id = path.split("/")[-2]
    monkeypatch.setattr(
        worklore_client,
        "load_fleet_settings",
        lambda: {
            "hub_url": f"http://{hub[0]}:{hub[1]}",
            "node_token": operator_token,
        },
    )
    binding = worklore_client.get_required_checks(work_id)["binding"]
    payload = observe(github.reader, binding, POLICY)
    view = worklore_client.record_required_checks(work_id, payload, idempotency_key="operator-client")
    assert view["state"] == "waiting"
    comparison = current_comparison(github.reader, view)
    assert worklore_client.compare_required_checks(work_id, comparison)["state"] == "green"


def test_fresh_native_etag_revalidation_can_confirm_unchanged_candidate(setup):
    hub, path, github, *_ = setup
    replies = iter([(200, pull(10), {"ETag": '"candidate"'}), *((304, {}) for _ in range(3))])
    github.responses["/pulls/10"] = lambda: next(replies)
    assert submit(hub, path, collect(hub, path, github))[1]["state"] == "waiting"
    assert compare_now(hub, path, github)["state"] == "green"
