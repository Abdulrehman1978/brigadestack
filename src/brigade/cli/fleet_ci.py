"""CI observation commands. Credentials come from existing node settings."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from .. import fleet_ci_node as node, fleet_ci_pr as pilot, fleet_client, fleet_home_guard


def register(sub: argparse._SubParsersAction) -> None:
    group = sub.add_parser("ci", help="Pull relay observations or reconcile CI through the node read budget.")
    commands = group.add_subparsers(dest="fleet_ci_command", required=True)
    pull = commands.add_parser("pull", help="Pull one bounded relay page and acknowledge it after Hub persistence.")
    pull.add_argument("--limit", type=int, default=100)
    reconcile = commands.add_parser(
        "reconcile", help="Repair hourly-due repository CI facts with bounded GET requests."
    )
    reconcile.add_argument("--target", type=Path, default=Path.cwd(), help="Workspace containing .brigade/repos.toml.")
    reconcile.add_argument(
        "--operator-plan",
        action="store_true",
        help="Use the configured admin bearer for private policy inventory discovery.",
    )
    collect = commands.add_parser("snapshot-prs", help="Collect a bounded set of public BrigadeStack PR facts.")
    collect.add_argument("--pr", type=int, action="append", required=True, help="PR number. Repeat for up to 30 PRs.")
    collect.add_argument("--state", type=Path, help="Use the GitHub read budget beside this private CI cache path.")
    show = commands.add_parser("show-pr", help="Read shared facts for one public BrigadeStack PR from the Hub.")
    show.add_argument("--pr", type=int, required=True)
    for parser in (collect, show):
        parser.add_argument("--repo", required=True, choices=(pilot.REPO,))
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=_dispatch)
    gate = commands.add_parser("gate", help="Publish a local focused-gate verify receipt by digest.")
    gate_commands = gate.add_subparsers(dest="fleet_ci_action", required=True)
    publish = gate_commands.add_parser("publish", help="Publish one receipt for the clean current head SHA.")
    publish.add_argument("--target", type=Path, default=Path.cwd(), help="Repository containing the verify receipt.")
    publish.add_argument("--run-id", required=True, help="Exact `brigade work verify run` receipt id.")
    publish.add_argument("--json", action="store_true")
    publish.set_defaults(func=_dispatch)
    for parser in (pull, reconcile):
        parser.add_argument("--state", type=Path, help="Private local cache path (default Brigade home / ci-node.db).")
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=_dispatch)


def _dispatch(args: argparse.Namespace) -> int:
    try:
        settings = fleet_client.load_fleet_settings()
        if not settings["hub_url"] or not settings["node_token"]:
            raise ValueError("CI observation commands require a Hub URL and this node token")
        common = dict(hub_url=settings["hub_url"], node_token=settings["node_token"])
        if args.fleet_ci_command == "show-pr":
            path = pilot.read_path(args.repo, args.pr)
            result = node.fetch_json(settings["hub_url"].rstrip("/") + path, token=settings["node_token"])
        elif args.fleet_ci_command == "snapshot-prs":
            from ..fleet_ci_pr_collect import collect

            state_path = args.state or fleet_home_guard.fleet_home() / "ci-node.db"
            result = collect(args.repo, args.pr, ledger_path=state_path.parent / "github-read-budget.db", **common)
        elif args.fleet_ci_command == "pull":
            state = node.NodeState(args.state or fleet_home_guard.fleet_home() / "ci-node.db")
            relay_url = os.environ.get("BRIGADE_CI_RELAY_URL", "")
            relay_token = os.environ.get("BRIGADE_CI_RELAY_TOKEN", "")
            if not relay_url or not relay_token:
                raise ValueError("configure BRIGADE_CI_RELAY_URL and BRIGADE_CI_RELAY_TOKEN")
            result = node.pull(state, relay_url=relay_url, relay_token=relay_token, limit=args.limit, **common)
        else:
            if args.fleet_ci_command == "reconcile":
                state = node.NodeState(args.state or fleet_home_guard.fleet_home() / "ci-node.db")
                admin = settings["admin_token"] if args.operator_plan else None
                if args.operator_plan and not admin:
                    raise ValueError("operator plan discovery requires the configured admin bearer")
                result = node.reconcile(state, target=args.target, admin_token=admin, **common)
            else:
                result = node.publish_gate(args.target, run_id=args.run_id, **common)
        print(
            json.dumps(result, sort_keys=True)
            if args.json
            else "CI: " + ", ".join(f"{k}={v}" for k, v in result.items())
        )
        if args.fleet_ci_command == "show-pr":
            return 0 if result.get("coverage") == "complete" and result.get("freshness") == "fresh" else 1
        return 1 if args.fleet_ci_command in ("reconcile", "snapshot-prs") and result.get("incomplete") else 0
    except sqlite3.Error:
        print("error: CI local storage unavailable", file=sys.stderr)
        return 2
    except (ValueError, OSError, fleet_client.FleetClientError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
