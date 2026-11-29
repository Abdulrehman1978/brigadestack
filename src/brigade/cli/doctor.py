"""brigade doctor command group."""

from __future__ import annotations

import argparse
from pathlib import Path


def register(sub: argparse._SubParsersAction) -> None:
    # doctor
    p_doctor = sub.add_parser(
        "doctor",
        help="Verify a target workspace (target-scoped checks only unless --operator).",
    )
    p_doctor.add_argument(
        "--target",
        "-t",
        type=Path,
        help="Inspection boundary. With --cwd, defaults to the launch directory's project root.",
    )
    p_doctor.add_argument("--cwd", type=Path, help="Inspect Codex user and project instructions from this directory.")
    p_doctor.add_argument(
        "--harness",
        choices=["generic", "openclaw", "hermes", "codex"],
        default="generic",
    )
    p_doctor.add_argument(
        "--operator",
        action="store_true",
        help="Include host-global operator checks (managed tools, components, OpenClaw, content guard).",
    )
    p_doctor.add_argument(
        "--full",
        action="store_true",
        help="Show every check instead of condensing long reports.",
    )
    p_doctor.add_argument("--json", action="store_true", help="Emit machine-readable JSON instead of text.")
    p_doctor.add_argument(
        "--agent",
        action="store_true",
        help="Agent-facing output: omit passes and emit only actionable findings (composes with --json).",
    )
    p_doctor.set_defaults(func=dispatch)


def dispatch(args) -> int:
    from .. import doctor as doctor_mod

    target = args.target
    if target is None:
        target = Path(".")
        if args.cwd is not None:
            from ..fleet_session_root import session_repository_root

            target = session_repository_root(Path.cwd(), harness=None)
    cwd_options = {"cwd": args.cwd} if args.cwd is not None else {}
    return doctor_mod.run(
        target=target,
        harness=args.harness,
        json_output=args.json,
        full=args.full,
        operator=args.operator,
        agent=args.agent,
        **cwd_options,
    )
