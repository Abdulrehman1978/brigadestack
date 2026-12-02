"""Closed-schema, point-in-time PR facts for the public BrigadeStack pilot."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlencode

from .claude_actions_evidence import _text
from .claude_review_evidence import _head, _timestamp
from .fleet_ci_board import _order_time, stamp

REPO = "escoffier-labs/brigadestack"
GATE = "ci-gate"
MAX_PRS = 30
MAX_PR_NUMBER = 2**31 - 1  # GitHub GraphQL Int
FRESH_SECONDS = 300
MAX_BODY = 32 * 1024
WRITE_QUERY = "kind=pr-snapshot"
WRITE_PATH = "/ci?" + WRITE_QUERY
SOURCE = "github-pr-snapshot"
CHECK_STATES = {"passing", "failing", "pending", "unknown", "not-applicable"}


def validate_repo(value: object) -> str:
    if value != REPO:
        raise ValueError(f"PR snapshots are limited to {REPO}")
    return REPO


def pr_number(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_PR_NUMBER:
        raise ValueError("invalid PR number")
    return value


def pr_numbers(value: object) -> list[int]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PRS:
        raise ValueError(f"request between 1 and {MAX_PRS} distinct PR numbers")
    numbers = [pr_number(item) for item in value]
    if len(set(numbers)) != len(numbers):
        raise ValueError("duplicate PR number")
    return sorted(numbers)


def read_path(repo: str, number: int) -> str:
    return "/ci?" + urlencode({"repo": validate_repo(repo), "pr": pr_number(number)})


def parse_read_query(query: str) -> tuple[str, int]:
    if len(query) > 150:
        raise ValueError("invalid PR snapshot query")
    fields = parse_qs(query, strict_parsing=True, max_num_fields=2)
    if set(fields) != {"repo", "pr"} or any(len(values) != 1 for values in fields.values()):
        raise ValueError("invalid PR snapshot query")
    number = fields["pr"][0]
    if len(number) > 10 or not number.isascii() or not number.isdecimal():
        raise ValueError("invalid PR number")
    return validate_repo(fields["repo"][0]), pr_number(int(number))


def _as_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _age(now: str, observed: str) -> float:
    return (_as_datetime(now) - _as_datetime(observed)).total_seconds()


def _optional_time(value: Any) -> str | None:
    timestamp = _timestamp(value)
    if value is not None and timestamp is None:
        raise ValueError("invalid PR provider timestamp")
    return timestamp


def _check(raw: Any, state: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != {"state", "updated_at", "completed_at"}:
        raise ValueError("invalid PR check fact")
    status = raw["state"]
    if not isinstance(status, str) or status not in CHECK_STATES:
        raise ValueError("invalid PR check state")
    updated, completed = _optional_time(raw["updated_at"]), _optional_time(raw["completed_at"])
    if (
        (state == "open") == (status == "not-applicable")
        or (status in {"passing", "failing", "pending"}) != (updated is not None)
        or (status in {"passing", "failing"}) != (completed is not None)
    ):
        raise ValueError("inconsistent PR check evidence")
    return {"state": status, "updated_at": updated, "completed_at": completed}


def validate_pr(raw: Any) -> dict[str, Any]:
    fields = {"number", "base", "head_sha", "state", "updated_at", "closed_at", "merged_at", "required_check"}
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ValueError("invalid PR snapshot fact")
    number = pr_number(raw["number"])
    base = _text(raw["base"], 255)
    head = _head(raw["head_sha"])
    updated = _timestamp(raw["updated_at"])
    closed, merged = _optional_time(raw["closed_at"]), _optional_time(raw["merged_at"])
    state = raw["state"]
    if (
        base is None
        or head is None
        or updated is None
        or not isinstance(state, str)
        or state not in {"open", "closed", "merged"}
        or (state == "open" and closed is not None)
        or (state == "closed" and closed is None)
        or (state == "merged") != (merged is not None)
        or any(_order_time(ts) > _order_time(updated) for ts in (closed, merged) if ts is not None)
    ):
        raise ValueError("inconsistent PR identity or lifecycle evidence")
    return dict(
        number=number,
        base=base,
        head_sha=head,
        state=state,
        updated_at=updated,
        closed_at=closed,
        merged_at=merged,
        required_check=_check(raw["required_check"], state),
    )


def store(conn: sqlite3.Connection, raw: Any, *, now: str | None = None) -> dict[str, Any]:
    now = stamp(now)
    if not isinstance(raw, dict) or set(raw) != {"repo", "repair_started_at", "requested", "observations"}:
        raise ValueError("invalid PR snapshot batch")
    repo = validate_repo(raw["repo"])
    started = _timestamp(raw["repair_started_at"])
    requested = pr_numbers(raw["requested"])
    observations = raw["observations"]
    if started is None or not isinstance(observations, list) or len(observations) > len(requested):
        raise ValueError("bounded PR snapshot batch and start marker required")
    facts = {}
    for raw_fact in observations:
        item = validate_pr(raw_fact)
        number = item["number"]
        times = (item["updated_at"], item["required_check"]["updated_at"], item["required_check"]["completed_at"])
        if (
            number in facts
            or number not in requested
            or any(_order_time(ts) > _order_time(now) for ts in times if ts is not None)
        ):
            raise ValueError("PR snapshot contains duplicate, out-of-scope, or future evidence")
        facts[number] = item
    if not 0 <= _age(now, started) <= FRESH_SECONDS:
        raise ValueError("PR snapshot start marker is stale or future-dated")
    accepted = False
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT visibility FROM ci_repo_state WHERE repo=?", (repo,)).fetchone()
        if current is None or current[0] != "public":
            raise PermissionError("PR snapshot requires confirmed public visibility")
        prior = conn.execute("SELECT repair_started_at, payload FROM ci_pr_snapshots WHERE repo=?", (repo,)).fetchone()
        if prior is None or _order_time(started) > prior[0]:
            # An older provider lifecycle can't replace a newer fact, even when
            # the collector has a newer start marker. Withdraw ambiguous facts.
            previous = json.loads(prior[1])["observations"] if prior else {}
            for number, item in list(facts.items()):
                before = previous.get(str(number))
                if before and _order_time(item["updated_at"]) < _order_time(before["updated_at"]):
                    del facts[number]
            payload = json.dumps({"requested": requested, "observations": facts}, separators=(",", ":"))
            conn.execute(
                "INSERT INTO ci_pr_snapshots (repo, repair_started_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT(repo) DO UPDATE SET repair_started_at=excluded.repair_started_at, payload=excluded.payload",
                (repo, _order_time(started), payload),
            )
            accepted = True
    known = sum(item["required_check"]["state"] != "unknown" for item in facts.values())
    return {
        "accepted": accepted,
        "incomplete": not accepted or known != len(requested),
        "scope": {"requested": requested, "observed": sorted(facts)},
    }


def load(conn: sqlite3.Connection, repo: str, number: int, *, now: str | None = None) -> dict[str, Any]:
    repo, number, now = validate_repo(repo), pr_number(number), stamp(now)
    # Keep the visibility check in the same read as the payload. The pilot
    # doesn't establish or override the repository visibility used by Deck.
    row = conn.execute(
        "SELECT p.repair_started_at, p.payload, e.updated_at "
        "FROM ci_repo_state AS r LEFT JOIN ci_pr_snapshots AS p ON p.repo=r.repo "
        "LEFT JOIN ci_check_runs AS e ON e.repo=r.repo AND e.kind='pull_request' AND e.object_id=? AND e.attempt=1 "
        "WHERE r.repo=? AND r.visibility='public'",
        (number, repo),
    ).fetchone()
    started = _timestamp(row[0]) if row else None
    payload = json.loads(row[1]) if row and started else {"requested": [], "observations": {}}
    requested = payload["requested"]
    observed = sorted(map(int, payload["observations"]))
    age = _age(now, started) if started else None
    freshness = "unknown" if age is None or age < 0 else "fresh" if age <= FRESH_SECONDS else "stale"
    item = payload["observations"].get(str(number))
    check: dict[str, Any] = {"state": "unknown", "updated_at": None, "completed_at": None}
    if started is None:
        coverage = "unavailable"
    elif number not in requested:
        coverage = "not-requested"
    elif item is None:
        coverage = "missing"
    elif row[2] and row[2] > _order_time(item["updated_at"]):
        coverage, item = "superseded", None
    else:
        evidence = item.pop("required_check")
        coverage = "incomplete" if evidence["state"] == "unknown" else "complete"
        if freshness == "fresh":
            check = evidence
    return {
        "repo": repo,
        "number": number,
        "source": SOURCE,
        "observed_at": started,
        "freshness": freshness,
        "age_seconds": age,
        "coverage": coverage,
        "scope": {"requested": requested, "observed": observed},
        "pr": item,
        "required_check": {"name": GATE, **check},
    }
