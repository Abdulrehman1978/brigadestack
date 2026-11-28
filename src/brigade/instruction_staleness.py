"""Weekly scan of instruction text. Only the report and inbox review records are persisted."""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import budgets, fleet_model_roster, harness_profiles, instruction_inventory, localio
from .bounded_read import read_regular_file
from .memory_care_instructions import field
from .templates import template_root

_KEY = "instruction_staleness"
_CONFIG = Path(".brigade/memory-care.toml")
_READ_LIMIT = instruction_inventory.INSPECTION_CEILING
_MAX_ROWS = 20
_KINDS = ("retired-model", "retired-tool", "over-budget")
_STATUSES = ("filed", "existing", "failed")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}")
_ROOT_LABEL = re.compile(r"^(?:~/|<root-[0-9]+>/|<external>/)")


@dataclass(frozen=True)
class Finding:
    path: str
    kind: str
    detail: str


def _config(target: Path) -> dict[str, Any]:
    read = read_regular_file(target / _CONFIG, max_bytes=_READ_LIMIT, require_stable=True)
    if read.reason == "missing":
        return {}
    if read.data is None:
        raise ValueError("could not read memory-care configuration")
    try:
        table = tomllib.loads(read.data.decode("utf-8")).get(_KEY, {})
    except ValueError:
        raise ValueError("could not parse memory-care configuration") from None
    if not isinstance(table, dict):
        raise ValueError("expected an [instruction_staleness] table")
    return table


def _path(raw: object, target: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("expected a nonempty path")
    return Path(os.path.abspath(target / Path(raw).expanduser()))


def _roots(config: Mapping[str, Any], key: str, defaults: Iterable[Path], target: Path) -> tuple[Path, ...]:
    if key not in config:
        return tuple(defaults)
    paths = config[key]
    if not isinstance(paths, list):
        raise ValueError(f"{key} must be an array of paths")
    return tuple(_path(path, target) for path in paths)


def _model_names(config: Mapping[str, Any], target: Path) -> tuple[set[str], str]:
    if "roster_file" in config:
        path = _path(config["roster_file"], target)
        read = read_regular_file(path, max_bytes=_READ_LIMIT, require_stable=True, no_follow=True)
        try:
            payload = json.loads(read.data) if read.data is not None else None
        except (ValueError, RecursionError):
            payload = None
        source = "file"
    else:
        from .fleet_client import FleetSpoolLockTimeout
        from .fleet_model_admission import fetch_versioned_roster

        try:
            result = fetch_versioned_roster(cache_write=False, inspect_only=True, lock_timeout=1.0)
        except FleetSpoolLockTimeout:
            return set(), "unavailable"
        payload = result.payload if result.ok else None
        source = "cache" if result.reason == "lkg" else "hub"
    rows = payload.get("retired_models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return set(), "unavailable"
    names = set()
    for row in rows:
        provider = row.get("provider") if isinstance(row, dict) else None
        family = row.get("family") if isinstance(row, dict) else None
        if not isinstance(provider, str) or not isinstance(family, str):
            return set(), "unavailable"
        name = fleet_model_roster.normalize_model(provider, family)
        if not _NAME.fullmatch(name):
            return set(), "unavailable"
        names.add(name.lower())
    return names, source


def _pattern(names: Iterable[str], *, family: bool) -> re.Pattern[str]:
    # A release suffix belongs to a retired model family. Substrings of other
    # identifiers (including adjacent version digits) do not count as mentions.
    alternatives = "|".join(re.escape(name) for name in sorted(names, key=lambda name: (-len(name), name)))
    if not alternatives:
        return re.compile(r"(?!)")
    tail = r"(?=$|[-/:][\w]|[^\w.-]|\.(?!\w))" if family else r"(?![\w-]|\.\w)"
    return re.compile(r"(?<![\w.-])(?:" + alternatives + ")" + tail, re.IGNORECASE | re.ASCII)


def _walk(root: Path) -> Iterator[Path]:
    try:
        if root.resolve() != root:
            return
    except (OSError, RuntimeError):
        return
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        for name in sorted(files):
            if Path(name).suffix.lower() in {".md", ".mdc"}:
                path = Path(directory) / name
                if not path.is_symlink():
                    yield path


def _instruction_files(workspaces: tuple[Path, ...], home: Path) -> set[Path]:
    inventory_config = instruction_inventory.InstructionsConfig()
    allowed = (*workspaces, home)
    # Inventory shares the actual loader's paths. Keep symlink targets within
    # the configured scope and give the home root its own pair of chain files.
    paths = {path for name in ("AGENTS.md", "CLAUDE.md") if (path := home / name).is_file()}
    for workspace in workspaces:
        inventory = instruction_inventory.discover(workspace, inventory_config, home=home)
        paths.update(item.real_path for item in inventory.files if item.exists)
    if not workspaces:
        inventory = instruction_inventory.discover(home, inventory_config, home=home)
        paths.update(item.real_path for item in inventory.files if item.exists)
    return {path for path in paths if any(path.is_relative_to(root) for root in allowed)}


def _label(path: Path, target: Path, home: Path, roots: tuple[Path, ...]) -> str:
    display = instruction_inventory.display_path(path, target=target, home=home)
    if display.startswith("<external>/"):
        for index, root in enumerate(roots, start=1):
            if path.is_relative_to(root):
                return f"<root-{index}>/{path.relative_to(root).as_posix()}"
    return display


def _findings(target: Path, config: Mapping[str, Any]) -> tuple[list[tuple[Path, Finding]], dict[str, Any]]:
    from .skills_cmd.registry import HARNESS_ADAPTERS

    home = _path(config.get("home_root", str(Path.home())), target)
    openclaw = home / ".openclaw/workspace"
    workspaces = _roots(config, "workspace_roots", (target, openclaw), target)
    rules = _roots(config, "rules_roots", (root / "rules" for root in workspaces), target)
    profiles = harness_profiles.resolve_user_profiles(harness="all", home=home, workspace=target)
    install_dirs = (Path("skills"), *(Path(adapter["install_path"]).parent for adapter in HARNESS_ADAPTERS.values()))
    skills = _roots(
        config,
        "skill_roots",
        (*(root / name for root in workspaces for name in install_dirs), *(p.skills_root for p in profiles)),
        target,
    )
    cards = _roots(config, "card_roots", (root / "memory/cards" for root in workspaces), target)
    budget = config.get("byte_budget", budgets.DEFAULT_LIMIT_BYTES)
    if _count(budget) < 1:
        raise ValueError("byte_budget must be a positive 64-bit integer")

    models, source = _model_names(config, target)
    tools = json.loads((template_root() / "memory-care/retired-tools.json").read_bytes())
    names = (("retired-model", _pattern(models, family=True)), ("retired-tool", _pattern(tools, family=False)))
    always_loaded = _instruction_files(workspaces, home)
    roots = (*workspaces, *rules, *skills, *cards)
    files = always_loaded | {path for root in (*rules, *skills, *cards) for path in _walk(root)}
    findings = []
    skipped = 0
    for path in sorted(files):
        read = read_regular_file(path, max_bytes=_READ_LIMIT, require_stable=True, no_follow=True)
        label = _label(path, target, home, roots)
        if path in always_loaded and read.size > budget:
            findings.append((path, Finding(label, "over-budget", f"{read.size} / {budget} bytes")))
        if read.data is None:
            skipped += read.reason != "missing"
            continue
        text = read.data.decode("utf-8", errors="replace")
        for kind, pattern in names:
            for match in sorted({match.group().lower() for match in pattern.finditer(text)}):
                findings.append((path, Finding(label, kind, match)))
    return findings, {
        "generated_at": localio.utc_now_iso(),
        "byte_budget": budget,
        "roster": source,
        "skipped_files": skipped,
    }


def _file_proposal(target: Path, path: Path, finding: Finding) -> tuple[str, str | None]:
    from .skills_cmd import inbox
    from .skills_cmd.registry import SkillsStatePathError

    detail_key = "" if finding.kind == "over-budget" else finding.detail
    key = "instruction-staleness:" + localio.canonical_json_digest([str(path), finding.kind, detail_key])
    evidence = f"{finding.kind} {field('path', finding.path)} {field('detail', finding.detail)}"
    contract = {
        "schema_version": 1,
        "reason": "The weekly instruction staleness scan found a file that needs cleanup.",
        "addressed_failure": evidence,
        "change_category": "clarification",
        "baseline_fingerprint": None,
        "expected_observable_behavior": [
            {"id": finding.kind, "description": f"A repeat scan no longer reports {evidence}."},
        ],
    }
    try:
        proposal_id, filed = inbox.file_cleanup_request(target=target, dedupe_key=key, contract=contract)
    except (OSError, SkillsStatePathError) as exc:
        print(f"warning: instruction cleanup proposal failed ({type(exc).__name__})", file=sys.stderr)
        return "failed", None
    return ("filed" if filed else "existing"), proposal_id


def scan(target: Path, *, file_proposals: bool = False) -> dict[str, Any]:
    """Read the configured roots and optionally file a request for every finding."""
    target = target.expanduser().resolve()
    findings, stats = _findings(target, _config(target))
    counts = dict.fromkeys(_STATUSES, 0)
    rows = []
    for path, finding in findings:
        row: dict[str, Any] = asdict(finding)
        if file_proposals:
            status, proposal_id = _file_proposal(target, path, finding)
            counts[status] += 1
            row.update(proposal_status=status, proposal_id=proposal_id)
        rows.append(row)
    return {**stats, "total": len(rows), "counts": counts, "findings": rows}


def _count(value: object) -> int:
    return value if type(value) is int and 0 <= value < (1 << 63) else 0


def report_payload(raw: object) -> dict[str, Any] | None:
    """Fit the last scan to the ratchet report and keep only scalar display fields."""
    from .outcome_ratchet_report import is_workspace_relative_path

    if not isinstance(raw, dict) or not isinstance(raw.get("generated_at"), str):
        return None
    counts = raw.get("counts")
    rows = []
    for row in raw.get("findings", [])[:_MAX_ROWS] if isinstance(raw.get("findings"), list) else []:
        if not isinstance(row, dict) or row.get("kind") not in _KINDS:
            continue
        path, detail = row.get("path"), row.get("detail")
        if not isinstance(path, str) or not is_workspace_relative_path(_ROOT_LABEL.sub("", path)):
            continue
        if not isinstance(detail, str):
            continue
        rows.append(
            {
                key: row[key][:240]
                for key in ("kind", "path", "detail", "proposal_id", "proposal_status")
                if isinstance(row.get(key), str)
            }
        )
    return {
        "generated_at": raw["generated_at"][:64],
        "byte_budget": _count(raw.get("byte_budget")),
        "roster": raw["roster"] if raw.get("roster") in ("file", "hub", "cache") else "unavailable",
        "skipped_files": _count(raw.get("skipped_files")),
        "total": max(len(rows), _count(raw.get("total"))),
        "counts": {key: _count(counts.get(key) if isinstance(counts, dict) else None) for key in _STATUSES},
        "findings": rows,
    }


def finding_lines(result: Mapping[str, Any], *, limit: int = _MAX_ROWS) -> list[str]:
    rows = result["findings"][:limit]
    lines = [
        f"{row['kind']} {field('path', row.get('path', ''))} {field('detail', row.get('detail', ''))}" for row in rows
    ]
    if result["total"] > len(rows):
        lines.append(f"+{result['total'] - len(rows)} more")
    return lines


def summary(result: Mapping[str, Any]) -> str:
    counts = " ".join(f"{key}={result['counts'][key]}" for key in _STATUSES)
    return (
        f"findings={result['total']} byte_budget={result['byte_budget']} "
        f"roster={result['roster']} skipped_files={result['skipped_files']} {counts}"
    )


def display(target: Path, *, report: bool, json_output: bool) -> int:
    from . import outcome_ratchet_report

    try:
        result = scan(target, file_proposals=report)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: instruction staleness scan failed ({field('reason', str(exc))})", file=sys.stderr)
        return 2
    if report and outcome_ratchet_report.merge_instruction_staleness(target, result) is None:
        return 2
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("instruction_staleness: " + summary(result))
        for line in finding_lines(result):
            print(f"  - {line}")
    return int(bool(result["counts"]["failed"]))
