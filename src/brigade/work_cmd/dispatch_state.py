"""Local dispatch intents, exclusive ownership, and digest-chained receipts."""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .. import localio, runguard
from ..inbox_lock import InboxLockTimeout, held_file_lock_descriptor

TERMINAL = frozenset({"completed", "failed", "canceled", "orphaned", "lost_race", "unknown"})
ACTIVE = frozenset({"planned", "claimed", "workspace_ready", "launching", "running"})
MAX_EVENT_BYTES = 64 * 1024 * 1024
MAX_EVENT_LINE_BYTES = 1024 * 1024
MAX_EVENTS = 100_000
_DISPATCH_LOCK_METADATA_PREFIX = b"BRIGADE-DISPATCH-LOCK-V1:"
_DISPATCH_LOCK_METADATA_LIMIT = 128


@dataclass(frozen=True)
class _EventHead:
    sequence: int
    digest: str | None
    identity: tuple[int, int, int, int, int] | None

    @property
    def size(self) -> int:
        return self.identity[2] if self.identity is not None else 0


# At most 32 small heads per active lease. No payloads or cross-lease trust.
_EVENT_HEADS: ContextVar[tuple[Path, OrderedDict[Path, _EventHead]] | None] = ContextVar(
    "dispatch_event_heads", default=None
)


def _identity(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        if os.name == "nt":
            # Match writer metadata through handles, since Windows path ctime can differ.
            with path.open("rb") as stream:
                return _identity(os.fstat(stream.fileno()))
        return _identity(path.stat())
    except FileNotFoundError:
        return None


def _lease_heads(directory: Path) -> OrderedDict[Path, _EventHead] | None:
    lease = _EVENT_HEADS.get()
    return lease[1] if lease is not None and directory.is_relative_to(lease[0]) else None


def _event_head(directory: Path) -> _EventHead:
    path = directory / "events.jsonl"
    heads = _lease_heads(directory)
    identity = _file_identity(path)
    cached = heads.pop(directory, None) if heads is not None else None
    if heads is not None and cached is not None and cached.identity == identity:
        heads[directory] = cached
        return cached
    rows = events(directory, repair_tail=True, last_only=True)
    validated = _file_identity(path)
    if validated != identity:
        # Repair can truncate the tail. Validate the repaired file under a
        # stable identity before retaining a head, including concurrent edits.
        rows = events(directory, repair_tail=True, last_only=True)
        if _file_identity(path) != validated:
            raise ValueError("dispatch event file changed during validation")
    return _EventHead(rows[-1]["sequence"] if rows else 0, rows[-1]["digest"] if rows else None, validated)


def _canonical(value: dict[str, Any]) -> bytes:
    # Dispatch uses JSON booleans in terminal taxonomy. Lifecycle canonical
    # encoding excludes them, so retain its byte format with normal JSON types.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def root(target: Path) -> Path:
    return target / ".brigade/dispatch"


@contextmanager
def dispatch_lock(target: Path) -> Iterator[None]:
    path = root(target) / "dispatch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with held_file_lock_descriptor(path, deadline_seconds=0) as held:
            held.verify()
            # Keep byte zero as the Windows lock byte. Invalidate any previous
            # owner's hint before publishing a complete framed record at byte 1.
            os.ftruncate(held.fd, 1)
            os.lseek(held.fd, 0, os.SEEK_SET)
            _write_dispatch_lock_bytes(held.fd, b"\0")
            os.lseek(held.fd, 1, os.SEEK_SET)
            record = _DISPATCH_LOCK_METADATA_PREFIX + str(os.getpid()).encode("ascii") + b"\n"
            _write_dispatch_lock_bytes(held.fd, record)
            os.ftruncate(held.fd, 1 + len(record))
            token = _EVENT_HEADS.set((root(target).resolve(), OrderedDict()))
            try:
                yield
            finally:
                _EVENT_HEADS.reset(token)
    except InboxLockTimeout as exc:
        holder = _dispatch_lock_holder(path)
        raise ValueError(f"dispatch.lock is held; last recorded owner pid {holder}") from exc


def holds_dispatch_lock() -> bool:
    """Report whether this context holds the dispatch lease.

    Derived dispatch state, such as the exclusion index, is written only by the
    lease holder so a dry-run plan or `dispatch status` never mutates the
    workspace.
    """
    return _EVENT_HEADS.get() is not None


def _write_dispatch_lock_bytes(fd: int, content: bytes) -> None:
    """Write all bytes or propagate the underlying failure."""
    offset = 0
    while offset < len(content):
        written = os.write(fd, content[offset:])
        if written <= 0:
            raise OSError("short write while updating dispatch lock metadata")
        offset += written


def _dispatch_lock_holder(path: Path) -> str:
    """Read a bounded, complete last-recorded PID hint outside locked byte zero."""
    if not path.is_file():
        return "unknown"
    try:
        with path.open("rb") as lock_file:
            lock_file.seek(1)
            metadata = lock_file.read(_DISPATCH_LOCK_METADATA_LIMIT)
        if len(metadata) >= _DISPATCH_LOCK_METADATA_LIMIT:
            return "unknown"
        if not metadata.startswith(_DISPATCH_LOCK_METADATA_PREFIX) or not metadata.endswith(b"\n"):
            return "unknown"
        holder = metadata[len(_DISPATCH_LOCK_METADATA_PREFIX) : -1].decode("ascii")
    except (OSError, UnicodeDecodeError):
        return "unknown"
    return holder if holder.isdecimal() and int(holder) > 0 else "unknown"


def sessions(target: Path) -> list[Path]:
    return sorted(
        (path.parent for path in root(target).glob("dispatch-*/session.json")),
        key=lambda directory: read(directory / "session.json")["created_at"],
    )


def intents(target: Path) -> list[tuple[Path, dict[str, Any]]]:
    rows = [(path, read(path)) for path in root(target).glob("dispatch-*/intents/*.json")]
    return sorted(rows, key=lambda row: (row[1]["created_at"], row[1]["intent_id"]))


def read(path: Path) -> dict[str, Any]:
    value = localio.read_json_dict(path)
    if value is None:
        raise ValueError(f"unreadable dispatch receipt: {path}")
    return value


def process_identity(pid: int) -> tuple[str | None, str | None]:
    """Linux start ticks distinguish PID reuse and detect unreaped zombies."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], fields[19]
    except (OSError, IndexError):
        return None, None


def child_alive(intent: dict[str, Any]) -> bool:
    launch = localio.read_json_dict(Path(intent["run_dir"]) / "dispatch-launch.json") if intent.get("run_dir") else None
    pid = launch.get("pid") if launch else intent.get("pid")
    expected = launch.get("process_token") if launch else intent.get("process_token")
    if type(pid) is not int or pid <= 0:
        pid, expected = intent.get("pid"), intent.get("process_token")
    if type(pid) is not int or pid <= 0:
        return False
    state, token = process_identity(pid)
    if state == "Z" or (expected is not None and token is not None and expected != token):
        return False
    return runguard._pid_is_active(pid)


def supervised(intent: dict[str, Any]) -> bool:
    return intent["state"] not in TERMINAL or (intent["state"] == "unknown" and child_alive(intent))


def live_children(target: Path) -> int:
    return sum(row["state"] in {"launching", "running", "unknown"} and child_alive(row) for _, row in intents(target))


def events(
    directory: Path, *, repair_tail: bool = False, last_only: bool = False, first_only: bool = False
) -> list[dict[str, Any]]:
    """Validate bounded records, ignoring an incomplete tail for readers.

    Only a lease holder may request repair. Readers leave a concurrent writer's
    partial append untouched. Append needs only the last validated envelope.
    """
    path = directory / "events.jsonl"
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    previous = None
    size = 0
    sequence = 0
    with path.open("r+b" if repair_tail else "rb") as stream:
        if os.fstat(stream.fileno()).st_size > MAX_EVENT_BYTES:
            raise ValueError("dispatch event byte bound exceeded")
        while line := stream.readline(MAX_EVENT_LINE_BYTES + 1):
            if size + len(line) > MAX_EVENT_BYTES or len(line) > MAX_EVENT_LINE_BYTES:
                raise ValueError("dispatch event byte bound exceeded")
            if not line.endswith(b"\n"):
                if repair_tail:
                    stream.truncate(size)
                    stream.flush()
                    os.fsync(stream.fileno())
                break
            sequence += 1
            if sequence > MAX_EVENTS:
                raise ValueError("dispatch event count bound exceeded")
            try:
                row = json.loads(line)
                digest = row.pop("digest")
                if (
                    row["previous_digest"] != previous
                    or type(row["sequence"]) is not int
                    or row["sequence"] != sequence
                ):
                    raise ValueError("dispatch event chain is broken")
                if hashlib.sha256(_canonical(row)).hexdigest() != digest:
                    raise ValueError("dispatch event digest mismatch")
                if (
                    not isinstance(row.get("event_type"), str)
                    or not isinstance(row.get("recorded_at"), str)
                    or not isinstance(row.get("payload"), dict)
                ):
                    raise ValueError("invalid dispatch event envelope")
            except (KeyError, TypeError, AttributeError, UnicodeError, RecursionError) as exc:
                raise ValueError("invalid dispatch event envelope") from exc
            row["digest"] = digest
            if last_only:
                rows[:] = [row]
            else:
                rows.append(row)
            if first_only:
                break
            previous = digest
            size += len(line)
    return rows


class EventCapacityError(ValueError):
    """A valid log has insufficient room for another complete envelope."""

    def __init__(self, message: str, directory: Path | None = None) -> None:
        super().__init__(message)
        self.directory = directory


def event_room(directory: Path, *, reserve_events: int) -> bool:
    """Reserve worst-case legal envelopes without consuming or raising limits."""
    head = _event_head(directory.resolve())
    return (
        head.sequence + reserve_events <= MAX_EVENTS
        and head.size + reserve_events * MAX_EVENT_LINE_BYTES <= MAX_EVENT_BYTES
    )


def _event_line(
    sequence: int, previous: str | None, recorded_at: str, name: str, payload: dict[str, Any]
) -> tuple[bytes, str]:
    row: dict[str, Any] = {
        "sequence": sequence,
        "event_type": name,
        "recorded_at": recorded_at,
        "previous_digest": previous,
        "payload": payload,
    }
    digest = row["digest"] = hashlib.sha256(_canonical(row)).hexdigest()
    return _canonical(row) + b"\n", digest


def event(directory: Path, name: str, payload: dict[str, Any]) -> None:
    directory = directory.resolve()
    head = _event_head(directory)
    sequence = head.sequence + 1
    if sequence > MAX_EVENTS:
        raise EventCapacityError("dispatch event count bound exceeded", directory)
    line, digest = _event_line(sequence, head.digest, localio.utc_now_iso(), name, payload)
    if len(line) > MAX_EVENT_LINE_BYTES or head.size + len(line) > MAX_EVENT_BYTES:
        raise EventCapacityError("dispatch event byte bound exceeded", directory)
    path = directory / "events.jsonl"
    heads = _lease_heads(directory)
    if heads is not None:
        heads.pop(directory, None)
    with path.open("ab") as stream:
        before = _identity(os.fstat(stream.fileno()))
        if (head.identity is not None and before != head.identity) or (head.identity is None and before[2] != 0):
            raise ValueError("dispatch event file changed before append")
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
        identity = _identity(os.fstat(stream.fileno()))
    if identity[2] != head.size + len(line) or _file_identity(path) != identity:
        raise ValueError("dispatch event file changed during append")
    if heads is not None:
        heads[directory] = _EventHead(sequence, digest, identity)
        if len(heads) > 32:
            heads.popitem(last=False)


def _fields(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: source[key] for key in keys if key in source}


_SESSION_FIELDS = (
    "schema",
    "created_at",
    "base_sha",
    "tool_version",
    "requested_wave",
    "dry_run",
    "max_total",
    "deadline",
    "spawn_delay",
    "no_wait",
    "commit",
    "watch",
    "interval",
    "drain_wait",
    "parent_watch",
    "exact_task_id",
)
_PLAN_FIELDS = (
    "schema",
    "ledger_digest",
    "wave",
    "cap",
    "live_children",
    "capacity",
    "batch_size",
    "ready_in_wave",
    "dispatch_count",
    "worker",
    "seat_map",
    "partition_mode",
    "partition_degraded",
    "exact_task_id",
)
_PLAN_LISTS = {
    "candidates": ("rank", "task_id", "task_item_revision", "seat"),
    "skipped": ("task_id", "reason"),
}
# Version 2 keeps the complete reconstruction fields while avoiding repeated
# field names in the line-bounded journal record. These aliases are receipt
# schema, not the public dispatch-show shape.
_SESSION_WIRE = {key: f"s{index:x}" for index, key in enumerate(_SESSION_FIELDS)}
_PLAN_WIRE = {key: f"p{index:x}" for index, key in enumerate(_PLAN_FIELDS)}
_PLANNED = "work.dispatch.planned"
_PLAN_ROWS = "work.dispatch.plan_rows"
_INTENT = "work.dispatch.intent"
_FINISHED = "work.dispatch.finished"
_INTENT_FIELDS = (
    "intent_id",
    "task_id",
    "claim_id",
    "run_id",
    "branch",
    "state",
    "state_seq",
    "created_at",
    "task_item_revision",
    "attempt_no",
    "seat",
    "base_sha",
    "claimed_item_revision",
    "released",
    "retry_exhausted",
)


def record_plan(directory: Path, session: dict[str, Any], plan: dict[str, Any]) -> None:
    """Record the plan once, splitting only its lists if a line would overflow."""
    header = {
        "dispatch_id": session["dispatch_id"],
        "plan_digest": plan["plan_digest"],
        "receipt_version": 2,
        "session": {_SESSION_WIRE[key]: value for key, value in _fields(session, _SESSION_FIELDS).items()},
        "plan": {_PLAN_WIRE[key]: value for key, value in _fields(plan, _PLAN_FIELDS).items()},
        "skipped_count": len(plan["skipped"]),
    }
    lists = {key: [_fields(row, fields) for row in plan[key]] for key, fields in _PLAN_LISTS.items()}

    # Estimate conservatively using the widest bounded sequence and digest.
    def size(name: str, payload: dict[str, Any]) -> int:
        line, _ = _event_line(MAX_EVENTS, "0" * 64, "2000-01-01T00:00:00.000000+00:00", name, payload)
        return len(line)

    if size(_PLANNED, {**header, **lists}) <= MAX_EVENT_LINE_BYTES:
        event(directory, _PLANNED, {**header, **lists})
        return
    event(directory, _PLANNED, header)
    for key, rows in lists.items():
        chunk: list[dict[str, Any]] = []
        payload = {"field": key, "rows": chunk}
        empty_size = size(_PLAN_ROWS, payload)
        chunk_size = empty_size
        for row in rows:
            row_size = len(_canonical(row))
            if chunk and chunk_size + row_size + 1 > MAX_EVENT_LINE_BYTES:
                event(directory, _PLAN_ROWS, payload)
                chunk = []
                payload = {"field": key, "rows": chunk}
                chunk_size = empty_size
            chunk_size += row_size + bool(chunk)
            chunk.append(row)
        if chunk:
            event(directory, _PLAN_ROWS, payload)


def finish_session(directory: Path, session: dict[str, Any]) -> None:
    session["finished_at"] = localio.utc_now_iso()
    try:
        event(directory, _FINISHED, {"finished_at": session["finished_at"]})
    except EventCapacityError:
        # Settling a session must still work after the last intent fills its log.
        pass
    localio.write_json(directory / "session.json", session)


def transition(path: Path, intent: dict[str, Any], state: str, **updates: Any) -> None:
    next_intent = dict(intent)
    next_intent.update(updates, state=state, state_seq=intent.get("state_seq", 0) + 1, updated_at=localio.utc_now_iso())
    # The receipt is a write-ahead transition. If replacement is interrupted,
    # recovery repeats the idempotent side effect from the older snapshot.
    payload = _fields(next_intent, _INTENT_FIELDS)
    terminal = next_intent.get("terminal")
    payload["terminal"] = None
    if isinstance(terminal, dict):
        payload["terminal"] = _fields(terminal, ("run_status", "failure_kind", "failure_phase", "infrastructure"))
        if isinstance(terminal.get("changes"), dict):
            payload["terminal"]["changes"] = _fields(
                terminal["changes"], ("branch", "head", "commit", "needs_review", "commit_failed")
            )
    event(path.parent.parent, _INTENT, payload)
    localio.write_json(path, next_intent)
    intent.update(next_intent)


def _resets(target: Path) -> dict[str, str]:
    resets: dict[str, str] = {}
    for path in (root(target) / "resets").glob("*.json"):
        row = read(path)
        task_id = row["task_id"]
        resets[task_id] = max(resets.get(task_id, ""), row["created_at"])
    return resets


def failure_counts(target: Path) -> dict[str, int]:
    """Return per-task failure counts folded from the intent receipts.

    The fold is advanced from the persisted exclusion index, so a watch tick
    reads only receipts it has not seen instead of the whole history.
    """
    from . import dispatch_index

    return dispatch_index.failure_counts(target)


def exclusions(target: Path) -> dict[str, str]:
    """Return tasks excluded from planning, from the index and live ledger.

    Claiming increments the planned revision once. Older receipts predate the
    explicit claimed revision field, so the completed arm falls back to
    ``task_item_revision + 1``.
    """
    from . import dispatch_index

    return dispatch_index.exclusions(target)


def _replay(
    directory: Path, rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Fold evidence for display. In particular, write-ahead events never drive recovery."""
    session: dict[str, Any] = {"dispatch_id": directory.name}
    plan: dict[str, Any] | None = None
    plan_header: dict[str, Any] | None = None
    plan_rows: dict[str, list[dict[str, Any]]] = {key: [] for key in _PLAN_LISTS}
    attempts: dict[str, dict[str, Any]] = {}
    ticks: dict[str, None] = {}
    for row in rows:
        payload = row["payload"]
        kind = row["event_type"]
        if kind == _PLANNED:
            dispatch_id = payload.get("dispatch_id")
            digest = payload.get("plan_digest")
            if dispatch_id == directory.name and isinstance(digest, str):
                session["plan_digest"] = digest
                plan = {"plan_digest": digest}
                version = payload.get("receipt_version")
                if version in {1, 2}:
                    if plan_header is not None or not isinstance(payload.get("session"), dict):
                        raise ValueError("invalid dispatch planned receipt")
                    plan_header = dict(payload)
                    if version == 2:
                        plan_header["session"] = _wire_fields(payload["session"], _SESSION_WIRE)
                        plan_header["plan"] = _wire_fields(payload.get("plan"), _PLAN_WIRE)
                    session.update(_fields(plan_header["session"], _SESSION_FIELDS))
                    for key in _PLAN_LISTS:
                        if key in payload:
                            _extend_plan_rows(plan_rows, key, payload[key])
            elif isinstance(dispatch_id, str) and dispatch_id.startswith("dispatch-"):
                ticks[dispatch_id] = None
        elif kind == _PLAN_ROWS and plan_header is not None:
            _extend_plan_rows(plan_rows, payload.get("field"), payload.get("rows"))
        elif kind == _INTENT:
            intent_id = payload.get("intent_id")
            if isinstance(intent_id, str):
                attempts[intent_id] = _fields(payload, _INTENT_FIELDS + ("terminal",))
        elif kind == _FINISHED:
            session.update(_fields(payload, ("finished_at",)))
        elif kind == "work.dispatch.opened":
            session["watch"] = True
        elif kind == "work.dispatch.closed":
            if isinstance(payload.get("reason"), str):
                session["close_reason"] = payload["reason"]
            session.update(_fields(payload, ("finished_at", "drain_wait", "launched")))
    if session.get("watch"):
        session["tick_sessions"] = list(ticks)
    if plan_header is not None:
        plan = _replay_plan(plan_header, plan_rows)
        session.update(_fields(plan, ("cap", "batch_size", "worker", "seat_map", "ledger_digest")))
    return session, plan, attempts


def _wire_fields(value: Any, aliases: dict[str, str]) -> dict[str, Any]:
    if not isinstance(value, dict) or any(key not in aliases.values() for key in value):
        raise ValueError("invalid compact dispatch receipt")
    reverse = {alias: key for key, alias in aliases.items()}
    return {reverse[key]: item for key, item in value.items()}


def _extend_plan_rows(plan_rows: dict[str, list[dict[str, Any]]], key: Any, rows: Any) -> None:
    if not isinstance(key, str) or key not in _PLAN_LISTS or not isinstance(rows, list):
        raise ValueError("invalid dispatch plan rows")
    fields = set(_PLAN_LISTS[key])
    if any(not isinstance(row, dict) or row.keys() != fields for row in rows):
        raise ValueError("invalid dispatch plan row")
    plan_rows[key].extend(rows)


def _replay_plan(header: dict[str, Any], rows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    plan = header.get("plan")
    if not isinstance(plan, dict):
        raise ValueError("invalid dispatch plan header")
    count, candidates, skipped = plan.get("dispatch_count"), plan.get("ready_in_wave"), header.get("skipped_count")
    if (
        type(count) is not int
        or type(candidates) is not int
        or type(skipped) is not int
        or not 0 <= count <= candidates
        or skipped < 0
    ):
        raise ValueError("invalid dispatch plan counts")
    actual = len(rows["candidates"]), len(rows["skipped"])
    if actual[0] > candidates or actual[1] > skipped:
        raise ValueError("dispatch plan row count exceeded")
    digest = header["plan_digest"]
    if actual != (candidates, skipped):
        # A truncated final record may leave a verified header without all rows.
        return {"plan_digest": digest}
    plan = {**_fields(plan, _PLAN_FIELDS), **rows, "selected": rows["candidates"][:count]}
    if localio.canonical_json_digest(plan) != digest:
        raise ValueError("dispatch plan digest mismatch")
    return {**plan, "plan_digest": digest}


def _show_directory(target: Path, dispatch_id: str) -> Path:
    directories = [
        directory
        for directory in root(target).glob("dispatch-*")
        if (dispatch_id == "latest" or directory.name.startswith(dispatch_id))
        and ((directory / "session.json").is_file() or (directory / "events.jsonl").is_file())
    ]
    if dispatch_id == "latest":

        def recorded_start(directory: Path) -> str:
            path = directory / "session.json"
            if path.exists():
                return str(read(path)["created_at"])
            first = events(directory, first_only=True)
            if not first:
                return ""
            session = first[0]["payload"].get("session")
            if first[0]["event_type"] == _PLANNED and isinstance(session, dict):
                return str(session.get("created_at", first[0]["recorded_at"]))
            return str(first[0]["recorded_at"])

        directories = sorted(directories, key=lambda directory: (recorded_start(directory), directory.name))[-1:]
    if len(directories) != 1:
        raise ValueError(f"dispatch id not found or ambiguous: {dispatch_id}")
    return directories[0]


def _show(directory: Path) -> dict[str, Any]:
    rows = events(directory)
    session, plan, attempts = _replay(directory, rows)
    missing = []
    session_path, plan_path = directory / "session.json", directory / "plan.json"
    if session_path.exists():
        session = read(session_path)
    else:
        missing.append("session")
    if plan_path.exists():
        plan = read(plan_path)
    else:
        missing.append("plan")
    snapshots = {path.stem: read(path) for path in (directory / "intents").glob("*.json")}
    if attempts.keys() - snapshots.keys():
        missing.append("intents")
    intent_rows = {**attempts, **snapshots}
    result: dict[str, Any] = {
        "session": session,
        "plan": plan,
        "intents": [intent_rows[key] for key in sorted(intent_rows)],
        "events": rows,
    }
    if missing:
        result["missing_snapshots"] = missing
    return result


def status(*, target: Path, dispatch_id: str | None = None, json_output: bool = False) -> int:
    if dispatch_id:
        row = _show(_show_directory(target, dispatch_id))
        tripped = (
            None
            if row.get("missing_snapshots")
            else sorted(key for key, count in failure_counts(target).items() if count >= 3)
        )
        print(json.dumps({"sessions": [row], "tripped_tasks": tripped}, indent=2))
        return 0
    rows: list[dict[str, Any]] = []
    for directory in sessions(target):
        rows.append(
            {
                "session": read(directory / "session.json"),
                "plan": read(directory / "plan.json"),
                "intents": [read(p) for p in sorted((directory / "intents").glob("*.json"))],
                "events": events(directory),
            }
        )
    payload: dict[str, Any] = {
        "sessions": rows,
        "tripped_tasks": sorted(key for key, count in failure_counts(target).items() if count >= 3),
    }
    if json_output:
        print(json.dumps(payload, indent=2))
    else:
        for row in rows:
            print(
                f"{row['session']['dispatch_id']}: " + ", ".join(f"{i['task_id']}={i['state']}" for i in row["intents"])
            )
        if payload["tripped_tasks"]:
            print("tripped: " + ", ".join(payload["tripped_tasks"]))
    return 0


def reset(*, target: Path, task_id: str, reason: str, json_output: bool = False, release_unknown: bool = False) -> int:
    from .ledger import locking

    if not reason.strip():
        raise ValueError("--reason must be nonempty")
    with dispatch_lock(target):
        tasks = locking._read_task_ledger(target)["tasks"]
        matches = [task["id"] for task in tasks if task["id"] == task_id] or [
            task["id"] for task in tasks if task["id"].startswith(task_id)
        ]
        if len(matches) != 1:
            raise ValueError(f"task id not found or ambiguous: {task_id}")
        unknown = (
            [(path, row) for path, row in intents(target) if row["task_id"] == matches[0] and row["state"] == "unknown"]
            if release_unknown
            else []
        )
        if any(child_alive(row) for _, row in unknown):
            raise ValueError("cannot release an unknown intent while its child is alive")
        receipt = {
            "schema": "brigade.work_dispatch_reset.v1",
            "task_id": matches[0],
            "reason": reason.strip(),
            "created_at": localio.utc_now_iso(),
            "released_unknown": [row["intent_id"] for _, row in unknown],
        }
        path = root(target) / "resets" / f"{uuid4().hex}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        localio.write_json_exclusive(path, receipt)
        for intent_path, row in unknown:
            transition(intent_path, row, "canceled", recovery={"reset_receipt": str(path), "reason": reason.strip()})
            locking._release_tasks(target, task_ids=[row["task_id"]], claim_ids=[row["claim_id"]])
    print(json.dumps(receipt) if json_output else f"reset: {matches[0]} ({reason.strip()})")
    return 0
