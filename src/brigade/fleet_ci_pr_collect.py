"""One public Octopool GraphQL read for an explicit, bounded PR set."""

from __future__ import annotations

import json
import re
from pathlib import Path
from time import time
from typing import Any

from . import fleet_ci_node as node, fleet_ci_pr as pilot
from .claude_review_evidence import _timestamp
from .dot.contracts import DotError
from .github_read_ledger import BudgetLedger
from .github_reader import SubprocessRunner

CHECK_LIMIT = 100
RESPONSE_BYTES = 4 * 1024 * 1024
QUOTA_FLOOR = 300
OCTOPOOL = "octopool"
BUDGET_ENDPOINT = "graphql"
ACTIONS_RUN = re.compile(
    rf"https://github\.com/{re.escape(pilot.REPO)}/actions/runs/[1-9][0-9]{{0,19}}"
    r"(?:/attempts/(?P<attempt>[1-9][0-9]{0,19}))?"
)


def _query(numbers: list[int]) -> str:
    owner, name = pilot.REPO.split("/")
    pulls = []
    for number in numbers:
        pulls.append(f"""
          pr{number}: pullRequest(number: {number}) {{
            number baseRefName headRefOid state updatedAt closedAt mergedAt
            commits(last: 1) {{ nodes {{ commit {{
              oid
              statusCheckRollup {{ contexts(first: {CHECK_LIMIT}) {{
                totalCount pageInfo {{ hasNextPage }}
                nodes {{
                  __typename
                  ... on CheckRun {{
                    id name isRequired(pullRequestNumber: {number}) status conclusion completedAt
                    checkSuite {{
                      matchingPullRequests(first: 2, states: OPEN) {{ nodes {{ number }} pageInfo {{ hasNextPage }} }}
                      workflowRun {{ url runNumber runAttempt updatedAt event file {{ path }} workflow {{ name }} }}
                    }}
                  }}
                  ... on StatusContext {{ context }}
                }}
              }} }}
            }} }} }}
          }}
        """)
    return (
        "query { rateLimit { cost remaining resetAt } "
        f'repository(owner: "{owner}", name: "{name}") {{ nameWithOwner isPrivate ' + "".join(pulls) + "} }"
    )


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _nodes(value: Any, *, limit: int) -> list[dict[str, Any]] | None:
    items = _object(value).get("nodes")
    if isinstance(items, list) and len(items) <= limit and all(isinstance(item, dict) for item in items):
        return items
    return None


def _page(value: Any, *, limit: int) -> list[dict[str, Any]] | None:
    page = _object(value)
    if _object(page.get("pageInfo")).get("hasNextPage") is not False:
        return None
    return _nodes(page, limit=limit)


def _check(number: int, raw: dict[str, Any]) -> dict[str, Any]:
    unknown = {"state": "unknown", "updated_at": None, "completed_at": None}
    commits = _nodes(raw.get("commits"), limit=1)
    commit = _object(commits[0].get("commit")) if commits else {}
    if commit.get("oid") != raw["headRefOid"]:
        return unknown
    page = _object(_object(commit.get("statusCheckRollup")).get("contexts"))
    items = _page(page, limit=CHECK_LIMIT)
    if items is None or type(page.get("totalCount")) is not int or page["totalCount"] != len(items):
        return unknown

    runs = {}
    ids = set()
    for item in items:
        kind = item.get("__typename")
        if kind not in ("CheckRun", "StatusContext"):
            return unknown
        name = item.get("name" if kind == "CheckRun" else "context")
        if not isinstance(name, str) or not name:
            return unknown
        if name != pilot.GATE:
            continue
        suite = _object(item.get("checkSuite"))
        matching = _page(suite.get("matchingPullRequests"), limit=2)
        run = _object(suite.get("workflowRun"))
        order = (run.get("runNumber"), run.get("runAttempt"))
        check_id, run_url = item.get("id"), run.get("url")
        run_path = ACTIONS_RUN.fullmatch(run_url) if isinstance(run_url, str) else None
        if (
            kind != "CheckRun"
            or type(item.get("isRequired")) is not bool
            or not matching
            or len(matching) != 1
            or type(matching[0].get("number")) is not int
            or matching[0]["number"] != number
            or not isinstance(check_id, str)
            or not check_id
            or check_id in ids
            or run_path is None
            or run_path["attempt"] not in (None, str(order[1]))
            or _object(run.get("file")).get("path") != ".github/workflows/ci.yml"
            or _object(run.get("workflow")).get("name") != "ci"
            or run.get("event") not in ("pull_request", "workflow_dispatch")
            or any(type(part) is not int or part < 1 for part in order)
            or order in runs
        ):
            return unknown
        ids.add(check_id)
        runs[order] = item, _timestamp(run.get("updatedAt"))

    if not runs:
        return unknown
    # Include optional same-name candidates in ranking. A newer run that is
    # no longer required cannot revive an older required run's success.
    check, updated = runs[max(runs)]
    if check["isRequired"] is not True or updated is None:
        return unknown
    status, conclusion = check.get("status"), check.get("conclusion")
    if status in ("QUEUED", "IN_PROGRESS", "PENDING", "REQUESTED", "WAITING") and conclusion is None:
        return {"state": "pending", "updated_at": updated, "completed_at": None}
    completed = _timestamp(check.get("completedAt"))
    if status != "COMPLETED" or completed is None:
        return unknown
    if conclusion == "SUCCESS":
        return {"state": "passing", "updated_at": updated, "completed_at": completed}
    if conclusion in ("ACTION_REQUIRED", "CANCELLED", "FAILURE", "STALE", "STARTUP_FAILURE", "TIMED_OUT"):
        return {"state": "failing", "updated_at": updated, "completed_at": completed}
    return unknown


def snapshot(payload: Any, numbers: list[int], *, started_at: str) -> dict[str, Any]:
    numbers = pilot.pr_numbers(numbers)
    value = _object(payload)
    repository = _object(_object(value.get("data")).get("repository"))
    observations = []
    if (
        not value.get("errors")
        and repository.get("nameWithOwner") == pilot.REPO
        and repository.get("isPrivate") is False
    ):
        for number in numbers:
            raw = _object(repository.get(f"pr{number}"))
            if type(raw.get("number")) is not int or raw["number"] != number:
                continue
            state = raw.get("state")
            if state not in ("OPEN", "CLOSED", "MERGED") or not {"closedAt", "mergedAt", "headRefOid"} <= raw.keys():
                continue
            check = (
                _check(number, raw)
                if state == "OPEN"
                else {"state": "not-applicable", "updated_at": None, "completed_at": None}
            )
            try:
                observations.append(
                    pilot.validate_pr(
                        {
                            "number": number,
                            "base": raw.get("baseRefName"),
                            "head_sha": raw["headRefOid"],
                            "state": state.lower(),
                            "updated_at": raw.get("updatedAt"),
                            "closed_at": raw["closedAt"],
                            "merged_at": raw["mergedAt"],
                            "required_check": check,
                        }
                    )
                )
            except ValueError:
                continue
    return {"repo": pilot.REPO, "repair_started_at": started_at, "requested": numbers, "observations": observations}


def _read(numbers: list[int], ledger: BudgetLedger) -> dict[str, Any]:
    with ledger.serialized(timeout=30) as conn:
        now = time()
        blocked = ledger.admission(conn, OCTOPOOL, OCTOPOOL, BUDGET_ENDPOINT, now, 5000)
        if blocked:
            ledger.record(
                conn, now=now, credential=OCTOPOOL, route=OCTOPOOL, status=None, state=blocked[0], attempted=False
            )
            return {}
        argv = [
            OCTOPOOL,
            "gh",
            "api",
            "graphql",
            "--hostname",
            "github.com",
            "--method",
            "POST",
            "--header",
            "Cache-Control: no-cache",
            "-f",
            f"query={_query(numbers)}",
        ]
        payload: dict[str, Any] = {}
        try:
            result = SubprocessRunner()(
                argv,
                env={"OCTOPOOL_NO_FALLBACK": "1", "OCTOPOOL_FRESH": "1"},
                max_bytes=RESPONSE_BYTES,
                timeout=30,
            )
            if result.returncode == 0 and not result.truncated and len(result.stdout) <= RESPONSE_BYTES:
                payload = _object(json.loads(result.stdout))
        except (DotError, OSError, ValueError, RecursionError):
            pass
        rate = _object(_object(payload.get("data")).get("rateLimit"))
        remaining, cost = rate.get("remaining"), rate.get("cost")
        reset_at = _timestamp(rate.get("resetAt"))
        reset = int(pilot._as_datetime(reset_at).timestamp()) if reset_at else None
        now = time()
        if (
            type(remaining) is not int
            or not 0 <= remaining <= 100000
            or type(cost) is not int
            or not 1 <= cost <= 5000
            or reset is None
        ):
            remaining, reset = None, None
        elif remaining < QUOTA_FLOOR and now < reset <= now + 7200:
            ledger.hold(conn, OCTOPOOL, OCTOPOOL, BUDGET_ENDPOINT, reset, "budget-exhausted")
        ledger.record(
            conn,
            now=now,
            credential=OCTOPOOL,
            route=OCTOPOOL,
            status=200 if payload else None,
            state="ok" if payload and payload.get("errors", []) == [] and reset is not None else "inconclusive",
            remaining=remaining,
            reset=reset,
        )
        return payload if reset is not None else {}


def collect(repo: str, numbers: list[int], *, ledger_path: Path, hub_url: str, node_token: str) -> dict[str, Any]:
    repo, numbers = pilot.validate_repo(repo), pilot.pr_numbers(numbers)
    origin = hub_url.rstrip("/")
    plan = node.fetch_json(origin + "/ci/work", token=node_token)
    started_at = _timestamp(plan.get("as_of"))
    repos = plan.get("repositories")
    if (
        started_at is None
        or not isinstance(repos, list)
        or not any(_object(entry) == {"repo": repo, "visibility": "public"} for entry in repos)
    ):
        raise ValueError("PR snapshot requires a confirmed public repository in the node CI work plan")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    payload = snapshot(_read(numbers, BudgetLedger(ledger_path)), numbers, started_at=started_at)
    result = node.fetch_json(origin + pilot.WRITE_PATH, token=node_token, body=payload)
    if type(result.get("accepted")) is not bool or type(result.get("incomplete")) is not bool:
        raise ValueError("Hub did not acknowledge PR snapshot")
    return result
