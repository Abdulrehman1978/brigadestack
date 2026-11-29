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

from . import budgets, fleet_model_roster, harness_profiles, instruction_inventory, localio, memory_cmd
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


def _read_config(target: Path) -> dict[str, Any]:
    read = read_regular_file(target / _CONFIG, max_bytes=_READ_LIMIT, require_stable=True)
    if read.reason == "missing":
        return {}
    if read.data is None:
        raise ValueError("could not read memory-care configuration")
    try:
        return tomllib.loads(read.data.decode("utf-8-sig"))
    except ValueError:
        raise ValueError("could not parse memory-care configuration") from None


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


def instruction_byte_budget(target: Path, config: Mapping[str, Any] | None = None) -> tuple[int, str]:
    """Return the per-file staleness budget and its configuration source."""
    if config is None:
        config = _read_config(target).get(_KEY, {})
        if not isinstance(config, dict):
            raise ValueError("expected an [instruction_staleness] table")
    if "byte_budget" not in config:
        return budgets.DEFAULT_LIMIT_BYTES, "brigade.budgets.DEFAULT_LIMIT_BYTES"
    budget = _count(config["byte_budget"])
    if budget < 1:
        raise ValueError("byte_budget must be a positive 64-bit integer")
    return budget, ".brigade/memory-care.toml [instruction_staleness].byte_budget"


def retired_names(target: Path, config: Mapping[str, Any] | None = None) -> tuple[set[str], set[str], str]:
    """Return configured retired model and packaged retired tool names.

    The roster lookup remains read-only.  ``config`` is accepted so the scanner
    can reuse the configuration it has already parsed; other callers get the
    target's effective instruction-staleness table.
    """
    if config is None:
        care = _read_config(target)
        candidate = care.get(_KEY, {})
        if not isinstance(candidate, dict):
            raise ValueError("expected an [instruction_staleness] table")
        config = candidate
    tools = json.loads((template_root() / "memory-care/retired-tools.json").read_bytes())
    if not isinstance(tools, list) or not all(isinstance(name, str) and name for name in tools):
        raise ValueError("invalid packaged retired tool names")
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
            return set(), set(tools), "unavailable"
        payload = result.payload if result.ok else None
        source = "cache" if result.reason == "lkg" else "hub"
    rows = payload.get("retired_models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return set(), set(tools), "unavailable"
    names = set()
    for row in rows:
        provider = row.get("provider") if isinstance(row, dict) else None
        family = row.get("family") if isinstance(row, dict) else None
        if not isinstance(provider, str) or not isinstance(family, str):
            return set(), set(tools), "unavailable"
        name = fleet_model_roster.normalize_model(provider, family)
        if not _NAME.fullmatch(name):
            return set(), set(tools), "unavailable"
        names.add(name.lower())
    return names, set(tools), source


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


def instruction_files(workspaces: tuple[Path, ...], home: Path) -> tuple[set[Path], tuple[Path, ...]]:
    """Discover bounded instruction chains for the configured workspaces.

    The session-root import intentionally stays lazy: the session package loads
    this scanner while importing, and making it eager creates an import cycle.
    """
    # The session package loads the report and scanner while importing.
    from .fleet_session_root import session_repository_root

    inventory_config = instruction_inventory.InstructionsConfig()
    allowed = [*workspaces, home]
    inherited_roots = []
    # Inventory shares the actual loader's paths. Keep symlink targets within
    # the configured scope and give the home root its own pair of chain files.
    paths = {path for name in ("AGENTS.md", "CLAUDE.md") if (path := home / name).is_file()}
    for workspace in workspaces:
        inventory = instruction_inventory.discover(workspace, inventory_config, home=home)
        paths.update(item.real_path for item in inventory.files if item.exists)
        if not workspace.is_dir():
            continue
        project = session_repository_root(workspace, harness=None)
        for directory in workspace.parents:
            if not directory.is_relative_to(project):
                break
            if directory not in allowed:
                allowed.append(directory)
            for name in (instruction_inventory.CODEX_OVERRIDE_NAME, "AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md"):
                path = directory / name
                if path.is_file() and path.resolve() == path:
                    paths.add(path)
            if directory == project or directory in workspaces or directory == home:
                inherited_roots.append(directory)
                break
    if not workspaces:
        inventory = instruction_inventory.discover(home, inventory_config, home=home)
        paths.update(item.real_path for item in inventory.files if item.exists)
    return {path for path in paths if any(path.is_relative_to(root) for root in allowed)}, tuple(inherited_roots)


def _location(path: Path, target: Path, home: Path, roots: tuple[Path, ...]) -> tuple[str, str, str]:
    if path.is_relative_to(target):
        relative = path.relative_to(target).as_posix()
        return "target", relative, relative
    if path.is_relative_to(home):
        relative = path.relative_to(home).as_posix()
        return "home", relative, f"~/{relative}"
    for index, root in enumerate(roots, start=1):
        if path.is_relative_to(root):
            relative = path.relative_to(root).as_posix()
            identifier = f"root-{index}"
            return identifier, relative, f"<{identifier}>/{relative}"
    raise ValueError("instruction path is outside the scan roots")


def _findings(target: Path) -> tuple[list[tuple[str, str, Finding]], dict[str, Any]]:
    from .skills_cmd.registry import HARNESS_ADAPTERS

    care = _read_config(target)
    config = care.get(_KEY, {})
    if not isinstance(config, dict):
        raise ValueError("expected an [instruction_staleness] table")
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
    default_cards = (
        root / card
        for root in workspaces
        for card in memory_cmd.config_from_mapping(care if root == target else _read_config(root)).card_roots
    )
    cards = _roots(config, "card_roots", default_cards, target)
    budget, _ = instruction_byte_budget(target, config)

    models, tools, source = retired_names(target, config)
    names = (("retired-model", _pattern(models, family=True)), ("retired-tool", _pattern(tools, family=False)))
    always_loaded, inherited_roots = instruction_files(workspaces, home)
    roots = (*workspaces, *inherited_roots, *rules, *skills, *cards)
    files = always_loaded | {path for root in (*rules, *skills, *cards) for path in _walk(root)}
    findings = []
    skipped = 0
    for path in sorted(files):
        read = read_regular_file(path, max_bytes=_READ_LIMIT, require_stable=True, no_follow=True)
        if read.data is not None:
            try:
                text = read.data.decode("utf-8")
            except UnicodeDecodeError:
                skipped += 1
                continue
            if "\0" in text:
                skipped += 1
                continue
        else:
            text = ""
        root_id, relative, label = _location(path, target, home, roots)
        if path in always_loaded and read.size > budget:
            findings.append((root_id, relative, Finding(label, "over-budget", f"{read.size} / {budget} bytes")))
        if read.data is None:
            skipped += read.reason != "missing"
            continue
        for kind, pattern in names:
            for match in sorted({match.group().lower() for match in pattern.finditer(text)}):
                findings.append((root_id, relative, Finding(label, kind, match)))
    return findings, {
        "generated_at": localio.utc_now_iso(),
        "byte_budget": budget,
        "roster": source,
        "skipped_files": skipped,
    }


def _file_proposal(target: Path, root_id: str, relative: str, finding: Finding) -> tuple[str, str | None]:
    from .skills_cmd import inbox
    from .skills_cmd.registry import SkillsStatePathError

    detail_key = "" if finding.kind == "over-budget" else finding.detail
    key = "instruction-staleness:" + localio.canonical_json_digest([root_id, relative, finding.kind, detail_key])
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
    findings, stats = _findings(target)
    counts = dict.fromkeys(_STATUSES, 0)
    rows = []
    for root_id, relative, finding in findings:
        row: dict[str, Any] = asdict(finding)
        if file_proposals:
            status, proposal_id = _file_proposal(target, root_id, relative, finding)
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
