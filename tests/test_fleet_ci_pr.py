"""The named PR pilot uses offline GitHub fixtures and a scratch Hub."""

import json
from datetime import datetime

import pytest

from brigade import fleet_ci_board as board, fleet_hub
from brigade.cli import main
from brigade.github_reader import CommandResult
from tests.test_fleet_ci import observation, select_policy


REPO = "escoffier-labs/brigadestack"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
NOW = "2026-10-21T12:04:00Z"
START = "2026-10-21T12:03:00Z"
LATER = "2026-10-21T12:03:30Z"
UPDATED = "2026-10-21T12:02:00Z"
RESET = "2026-10-21T13:00:00Z"


def gate(number, *, required=True, attempt=1, path=".github/workflows/ci.yml"):
    return {
        "__typename": "CheckRun",
        "name": "ci-gate",
        "id": f"check-{number}-{attempt}",
        "isRequired": required,
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        "completedAt": UPDATED,
        "checkSuite": {
            "matchingPullRequests": {"nodes": [{"number": number}], "pageInfo": {"hasNextPage": False}},
            "workflowRun": {
                "runNumber": 10,
                "url": f"https://github.com/{REPO}/actions/runs/10",
                "runAttempt": attempt,
                "updatedAt": UPDATED,
                "event": "pull_request",
                "file": {"path": path},
                "workflow": {"name": "ci"},
            },
        },
    }


def pr(number, *, head=HEAD, state="OPEN", contexts=None):
    items = [gate(number)] if contexts is None else contexts
    return {
        "number": number,
        "baseRefName": "main",
        "headRefOid": head,
        "state": state,
        "updatedAt": UPDATED,
        "closedAt": None if state == "OPEN" else UPDATED,
        "mergedAt": UPDATED if state == "MERGED" else None,
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {
                            "contexts": {
                                "totalCount": len(items),
                                "nodes": items,
                                "pageInfo": {"hasNextPage": False},
                            },
                        },
                    },
                },
            ],
        },
    }


class Provider:
    def __init__(self, **prs):
        self.response = {
            "data": {
                "repository": {"nameWithOwner": REPO, "isPrivate": False, **prs},
                "rateLimit": {"cost": 31, "remaining": 4700, "resetAt": RESET},
            },
        }
        self.calls = []

    def __call__(self, argv, *, env, max_bytes, timeout):
        self.calls.append((list(argv), env))
        return CommandResult(0, json.dumps(self.response).encode())


@pytest.fixture
def ci_db(tmp_path):
    db_path = tmp_path / "hub.db"
    with fleet_hub.init_db(db_path):
        pass
    conn = fleet_hub.open_db(db_path)
    try:
        select_policy(conn, REPO)
        board.store(conn, {"repositories": [observation(repo=REPO)]}, now=NOW)
        yield db_path, conn
    finally:
        conn.close()


def test_collect_and_show_named_terminal_prs_without_provider_on_reader(ci_db, tmp_path, monkeypatch, capsys):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector

    _, conn = ci_db
    provider = Provider(pr4=pr(4), pr5=pr(5, state="MERGED"), pr6=pr(6, state="CLOSED"))
    hub_calls = []

    def transport(url, *, token, body=None):
        hub_calls.append(url)
        if url.endswith("/ci/work"):
            return {**board.work_plan(conn, operator=False), "as_of": START}
        if body is not None:
            return pilot.store(conn, body, now=NOW)
        return pilot.load(conn, REPO, 5, now=NOW)

    monkeypatch.setattr(collector.node, "fetch_json", transport)
    monkeypatch.setattr(collector, "SubprocessRunner", lambda: provider)
    monkeypatch.setattr(collector, "time", lambda: datetime.fromisoformat(NOW).timestamp())
    monkeypatch.setattr(
        "brigade.fleet_client.load_fleet_settings",
        lambda: {"hub_url": "http://localhost", "node_token": "fixture-node"},
    )
    rc = main(
        [
            "fleet",
            "ci",
            "snapshot-prs",
            "--repo",
            REPO,
            "--pr",
            "4",
            "--pr",
            "5",
            "--pr",
            "6",
            "--pr",
            "7",
            "--state",
            str(tmp_path / "ci-node.db"),
            "--json",
        ]
    )
    assert rc == 1
    result = json.loads(capsys.readouterr().out)
    assert result["incomplete"]
    assert len(provider.calls) == 1
    argv, env = provider.calls[0]
    query = next(arg for arg in argv if arg.startswith("query="))
    assert all(f"pullRequest(number: {n})" in query for n in [4, 5, 6, 7])
    assert "pullRequests(" not in query
    assert "closedAt mergedAt" in query
    assert env == {"OCTOPOOL_NO_FALLBACK": "1", "OCTOPOOL_FRESH": "1"}
    assert pilot.load(conn, REPO, 4, now=NOW)["required_check"]["state"] == "passing"
    assert pilot.load(conn, REPO, 6, now=NOW)["pr"]["closed_at"] == UPDATED
    assert pilot.load(conn, REPO, 7, now=NOW)["coverage"] == "missing"
    assert pilot.load(conn, REPO, 8, now=NOW)["coverage"] == "not-requested"

    rc = main(["fleet", "ci", "show-pr", "--repo", REPO, "--pr", "5", "--json"])
    assert rc == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["pr"]["state"] == "merged"
    assert shown["pr"]["merged_at"] == UPDATED
    assert shown["pr"]["head_sha"] == HEAD
    assert shown["age_seconds"] == 60
    assert shown["scope"] == {"requested": [4, 5, 6, 7], "observed": [4, 5, 6]}
    assert len(provider.calls) == 1
    assert hub_calls[-1] == "http://localhost/ci?repo=escoffier-labs%2Fbrigadestack&pr=5"


def test_force_push_discards_old_checks_and_rejects_reordered_snapshot(ci_db):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector

    _, conn = ci_db
    original = Provider(pr4=pr(4)).response
    first = collector.snapshot(original, [4], started_at=START)
    assert pilot.store(conn, first, now=NOW)["accepted"]
    assert pilot.load(conn, REPO, 4, now=NOW)["required_check"]["state"] == "passing"

    changed = pr(4, head=NEW_HEAD)
    changed["commits"]["nodes"][0]["commit"]["oid"] = HEAD
    second = collector.snapshot(Provider(pr4=changed).response, [4], started_at=LATER)
    assert pilot.store(conn, second, now=NOW)["accepted"]
    assert not pilot.store(conn, first, now=NOW)["accepted"]
    assert not pilot.store(conn, second, now=NOW)["accepted"]
    result = pilot.load(conn, REPO, 4, now=NOW)
    assert result["pr"]["head_sha"] == NEW_HEAD
    assert result["required_check"]["state"] == "unknown"
    assert result["coverage"] == "incomplete"
    aged = pilot.load(conn, REPO, 4, now="2026-10-21T12:20:00Z")
    assert aged["freshness"] == "stale"
    assert board.load_view(conn, now=NOW)["repositories"][0]["head"]["sha"] == HEAD


@pytest.mark.parametrize(
    ("later", "expected"),
    [
        ({"status": "IN_PROGRESS", "conclusion": None, "completedAt": None}, "pending"),
        ({"conclusion": "FAILURE"}, "failing"),
        ({"conclusion": "SKIPPED"}, "unknown"),
        ({"isRequired": False}, "unknown"),
        ({"isRequired": None}, "unknown"),
        ({"id": "check-4-1"}, "unknown"),
    ],
)
def test_representative_check_uses_latest_trusted_attempt(later, expected):
    from brigade import fleet_ci_pr_collect as collector

    # GitHub need not return its check contexts in attempt order.
    response = Provider(pr4=pr(4, contexts=[{**gate(4, attempt=2), **later}, gate(4)])).response
    fact = collector.snapshot(response, [4], started_at=START)["observations"][0]
    assert fact["required_check"]["state"] == expected


@pytest.mark.parametrize("failure", ["truncated", "missing", "miscounted", "wrong-workflow", "wrong-pr", "optional"])
def test_incomplete_or_untrusted_check_page_is_unknown(failure):
    from brigade import fleet_ci_pr_collect as collector

    items = [gate(4)]
    if failure == "wrong-workflow":
        items = [gate(4, path=".github/workflows/optional.yml")]
    elif failure == "wrong-pr":
        items = [gate(5)]
    elif failure == "optional":
        items = [gate(4, required=False)]
    pull = pr(4, contexts=items)
    commit = pull["commits"]["nodes"][0]["commit"]
    page = commit["statusCheckRollup"]["contexts"]
    if failure == "truncated":
        page["pageInfo"]["hasNextPage"] = True
    elif failure == "missing":
        page.pop("pageInfo")
    elif failure == "miscounted":
        page["totalCount"] += 1

    fact = collector.snapshot(Provider(pr4=pull).response, [4], started_at=START)["observations"][0]
    assert fact["number"] == 4
    assert fact["required_check"]["state"] == "unknown"


@pytest.mark.parametrize("failure", ["private", "unknown", "other-repo", "graphql-errors", "alias", "terminal-time"])
def test_unproven_pr_identity_does_not_create_a_fact(failure):
    from brigade import fleet_ci_pr_collect as collector

    response = Provider(pr4=pr(4, state="MERGED")).response
    repo = response["data"]["repository"]
    if failure == "private":
        repo["isPrivate"] = True
    elif failure == "unknown":
        repo.pop("isPrivate")
    elif failure == "other-repo":
        repo["nameWithOwner"] = "example/elsewhere"
    elif failure == "graphql-errors":
        response["errors"] = [{"message": "partial response"}]
    elif failure == "alias":
        repo["pr4"]["number"] = 5
    elif failure == "terminal-time":
        repo["pr4"]["mergedAt"] = None
    assert collector.snapshot(response, [4], started_at=START)["observations"] == []


def test_budget_enforces_one_query_and_blocks_further_attempts(ci_db, tmp_path, monkeypatch):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector
    from brigade.github_read_ledger import BudgetLedger

    _, conn = ci_db
    ledger_path = tmp_path / "budget.db"
    provider = Provider(pr4=pr(4))
    provider.response["data"]["rateLimit"]["remaining"] = 299
    plan_time = START

    def transport(url, *, token, body=None):
        if url.endswith("/ci/work"):
            return {**board.work_plan(conn, operator=False), "as_of": plan_time}
        return pilot.store(conn, body, now=NOW)

    monkeypatch.setattr(collector.node, "fetch_json", transport)
    monkeypatch.setattr(collector, "SubprocessRunner", lambda: provider)
    clock = datetime.fromisoformat(NOW).timestamp()
    monkeypatch.setattr(collector, "time", lambda: clock)

    def collect(numbers):
        return collector.collect(
            REPO, numbers, ledger_path=ledger_path, hub_url="http://localhost", node_token="fixture-node"
        )

    with pytest.raises(ValueError, match="distinct PR numbers"):
        collect(list(range(1, 32)))
    with pytest.raises(ValueError, match="duplicate"):
        collect([4, 4])
    with pytest.raises(ValueError, match="invalid PR number"):
        collect([0])
    assert not provider.calls
    assert not collect([4])["incomplete"]
    plan_time = LATER
    assert collect([4])["incomplete"]
    assert len(provider.calls) == 1
    assert pilot.load(conn, REPO, 4, now=NOW)["required_check"]["state"] == "unknown"

    ledger = BudgetLedger(ledger_path)
    with ledger.serialized() as ledger_conn:
        report = ledger.summary(ledger_conn, clock)
    assert report["requests"] == 1
    assert report["fallbacks"] == 0
    assert report["budget_exhausted"] == 1


def test_stale_invalid_batches_keep_original_durable_fact(ci_db):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector

    path, conn = ci_db
    payload = collector.snapshot(Provider(pr4=pr(4)).response, [4], started_at=START)
    assert pilot.store(conn, payload, now=NOW)["accepted"]
    with pytest.raises(ValueError, match="stale"):
        pilot.store(conn, {**payload, "repair_started_at": UPDATED}, now="2026-10-21T12:07:30Z")
    with pytest.raises(ValueError, match="future"):
        pilot.store(conn, {**payload, "repair_started_at": RESET}, now=NOW)
    with pytest.raises(ValueError, match="invalid PR snapshot fact"):
        bad = {**payload["observations"][0], "arbitrary_provider_payload": "blocked"}
        pilot.store(conn, {**payload, "observations": [bad]}, now=NOW)

    reader = fleet_hub.open_db(path)
    try:
        fresh = pilot.load(reader, REPO, 4, now=NOW)
        assert fresh["freshness"] == "fresh"
        assert fresh["required_check"]["state"] == "passing"
        stale = pilot.load(reader, REPO, 4, now="2026-10-21T12:08:01Z")
        assert stale["freshness"] == "stale"
        assert stale["required_check"]["state"] == "unknown"
    finally:
        reader.close()


def test_additive_pilot_uses_existing_ci_auth_and_visibility(ci_db, tmp_path, monkeypatch):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector
    from tests.test_fleet_ci import handler

    path, conn = ci_db
    _, token = fleet_hub.add_node(conn, "pilot-fixture")
    # Model a current-version Hub created before the pilot's new table.
    with conn:
        conn.execute("DROP TABLE ci_pr_snapshots")
    fleet_hub.init_db(path).close()

    stamp = pilot.stamp
    monkeypatch.setattr(pilot, "stamp", lambda value=None: stamp(value or NOW))
    payload = collector.snapshot(Provider(pr4=pr(4)).response, [4], started_at=START)
    read = pilot.read_path(REPO, 4)
    original_board = board.load_view(conn, now=NOW)

    def request(method, route, bearer=None, body=None):
        h, out, _ = handler(tmp_path, route, bearer, body)
        getattr(h, f"do_{method}")()
        return out[0]

    def deny(*args, **kwargs):
        pytest.fail("Hub attempted outbound access")

    monkeypatch.setattr("socket.socket.connect", deny)
    monkeypatch.setattr("subprocess.Popen", deny)
    assert request("GET", read)[0] == 401
    assert request("POST", pilot.WRITE_PATH, "example-admin", payload)[0] == 403
    assert request("POST", pilot.WRITE_PATH, token, payload)[1]["accepted"]
    assert request("GET", read, token)[1]["pr"]["head_sha"] == HEAD
    assert request("GET", read, "example-admin")[1]["pr"]["head_sha"] == HEAD
    assert request("GET", "/ci?unexpected=1")[0] == 400
    assert request("GET", "/ci?repo=example%2Fprivate&pr=4", token)[0] == 400
    assert board.load_view(conn, now=NOW) == original_board

    for visibility in ("private", "unknown"):
        board.store(conn, {"repositories": [observation(repo=REPO, visibility=visibility)]}, now=NOW)
        hidden = request("GET", read, token)
        assert hidden[1]["coverage"] == "unavailable"
        assert hidden[1]["scope"] == {"requested": [], "observed": []}
        assert hidden[1]["pr"] is None
        assert request("POST", pilot.WRITE_PATH, token, payload)[0] == 403


def test_newer_provider_lifecycle_withdraws_older_head_identity(ci_db):
    from brigade import fleet_ci_pr as pilot, fleet_ci_pr_collect as collector

    _, conn = ci_db
    payload = collector.snapshot(Provider(pr4=pr(4)).response, [4], started_at=START)
    pilot.store(conn, payload, now=NOW)
    board.store(
        conn,
        {
            "events": [
                {
                    "repo": REPO,
                    "event": "pull_request",
                    "action": "synchronize",
                    "pr_number": 4,
                    "head_sha": NEW_HEAD,
                    "updated_at": LATER,
                }
            ]
        },
        now=NOW,
    )
    view = pilot.load(conn, REPO, 4, now=NOW)
    assert view["coverage"] == "superseded"
    assert view["pr"] is None
    assert view["required_check"]["state"] == "unknown"
