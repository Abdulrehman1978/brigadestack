"""Bridge a live holder's exact full-gate receipt to a bounded Worklore checkpoint."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import receipt_json, worklore_client as client, worklore_ownership as ownership
from ..worklore_campaigns import canonical_identity
from ..dot.transport import ConfigurationError, load_hub_token_file
from ..worklore_validate import WorkloreValidationError, safe_text
from . import helpers, verification, verify_ci, verify_receipt_details

_GATE = "./scripts/verify"
_VERIFY = {"kind": "verify", "resume_condition": ""}
_WAIT = {
    "kind": "blocked",
    "resume_condition": "Retry the local full verification gate when a local verification slot is available.",
}
_RUN_ID = r"[0-9]{8}-[0-9]{6}-work-verify-[0-9a-f]{6}"
_COUNTER = r"[1-9][0-9]{0,9}"
_OBSERVATION = rf"({_COUNTER})\.([0-9]{{20}})\.(busy|observed)\.{_RUN_ID}"
_LEGACY_REF = re.compile(rf"verify-full\.v1\.{_OBSERVATION}")
_REF = re.compile(rf"verify-full\.v2\.{_OBSERVATION}\.({_COUNTER})\.({_COUNTER})")
_MAX_PUBLISH_ATTEMPTS = 3
_PUBLICATION_ERRORS = (
    client.FleetClientError,
    WorkloreValidationError,
    ValueError,
    OSError,
    KeyError,
    TypeError,
    RecursionError,
)


def _clean(target: Path) -> bool:
    status = helpers._git(target, "status", "--porcelain=v1", "--untracked-files=normal", "--ignore-submodules=none")
    return status.returncode == 0 and not status.stdout


def _matches_origin(target: Path, repo_identity: str) -> bool:
    origin = canonical_identity(verify_ci._github_repository(target) or "")
    return origin is not None and origin == canonical_identity(repo_identity)


@dataclass(frozen=True)
class ObservationRef:
    generation: int
    stamp: str
    outcome: str
    ref: str
    anchor: int = 0
    applied: int = 0

    @classmethod
    def parse(cls, ref: str) -> ObservationRef | None:
        if match := _REF.fullmatch(ref):
            generation, stamp, outcome, anchor, applied = match.groups()
            if int(anchor) < int(applied):
                return cls(int(generation), stamp, outcome, ref, int(anchor), int(applied))
        if match := _LEGACY_REF.fullmatch(ref):
            generation, stamp, outcome = match.groups()
            return cls(int(generation), stamp, outcome, ref)
        return None


@dataclass(frozen=True)
class Checkpoint:
    generation: int
    revision: int
    repo_identity: str
    source_revision: str
    write_scope: list[str]
    next_action: dict[str, str]
    evidence_refs: list[dict[str, str]]

    @classmethod
    def read(cls, work_id: str, nonce: str) -> Checkpoint:
        raw = client.get_ownership(work_id, holder_nonce=nonce)["ownership"]
        if raw["state"] != "owned":
            raise ValueError("ownership is not active")
        parsed = ownership._parse(
            {
                "action": "checkpoint",
                **{key: raw[key] for key in ownership._FIELDS["checkpoint"] - {"action"}},
            }
        )
        return cls(
            generation=parsed["generation"],
            revision=ownership._integer(raw["revision"], minimum=1),
            repo_identity=parsed["repo_identity"],
            source_revision=parsed["source_revision"],
            write_scope=parsed["write_scope"],
            next_action=parsed["next_action"],
            evidence_refs=parsed["evidence_refs"],
        )

    def wait_record(self) -> ObservationRef | None:
        records = []
        for evidence in self.evidence_refs:
            if evidence["kind"] != "receipt" or evidence["source_revision"] != self.source_revision:
                continue
            if record := ObservationRef.parse(evidence["ref"]):
                records.append(record)
        if len(records) > 1:
            raise ValueError("ambiguous full-gate evidence")
        return records[0] if records else None

    def allows_observation(self, record: ObservationRef | None) -> bool:
        return self.next_action == _VERIFY or (
            self.next_action == _WAIT
            and record is not None
            and record.outcome == "busy"
            and record.generation <= self.generation
        )


@dataclass(frozen=True)
class OwnedVerification:
    work_id: str
    nonce: str = field(repr=False)
    target: Path
    before: Checkpoint
    tree: str

    @classmethod
    def bind(cls, work_id: str, holder_file: Path, target: Path) -> OwnedVerification:
        work_id = safe_text(work_id, "work_id", max_len=128)
        nonce = load_hub_token_file(holder_file)
        ownership.nonce_hash(nonce)
        before = Checkpoint.read(work_id, nonce)
        if not before.allows_observation(before.wait_record()):
            raise ValueError("checkpoint has another next action")
        git = verify_ci._head_identity(target)
        if (
            git is None
            or git[0] != before.source_revision
            or helpers._git_value(target, "rev-parse", "--show-toplevel") != str(target)
            or not _matches_origin(target, before.repo_identity)
            or not _clean(target)
            or not (helpers._git_value(target, "ls-tree", git[0], "--", "scripts/verify") or "").startswith(
                "100755 blob "
            )
        ):
            raise ValueError("checkpoint does not match the verification target")
        return cls(work_id, nonce, target, before, git[1])

    def observation(self, receipt: dict[str, Any], rc: int) -> tuple[str, str, str]:
        run_id = receipt["run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(_RUN_ID, run_id):
            raise ValueError("invalid receipt identifier")
        run_dir = helpers._verify_runs_root(self.target) / run_id
        if (
            receipt["target"] != str(self.target)
            or receipt["baseline_commit"] != self.before.source_revision
            or receipt["git"]["head"] != self.before.source_revision
            or receipt["tree_fingerprint"] != self.tree
            or receipt["tree_fingerprint_after"] != self.tree
            or receipt.get("bookkeeping_error")
            or receipt.get("reused_from")
            or receipt["planned_commands"] != [_GATE]
            or receipt_json.read(run_dir / "receipt.json") != receipt
            or not _matches_origin(self.target, self.before.repo_identity)
            or not _clean(self.target)
        ):
            raise ValueError("no committed receipt for the bound candidate")
        (command,) = receipt["commands"]
        if command["argv"] != [_GATE] or command["env"]:
            raise ValueError("unexpected full-gate command")
        status = receipt["status"]
        if status == "busy" and command["status"] == "busy" and rc == command["exit_code"] == 75:
            with (run_dir / "command-1-stderr.log").open("rb") as log:
                if verify_receipt_details.BUSY_MARKER.encode() not in log.read(4096).splitlines():
                    raise ValueError("missing full-gate contention marker")
            outcome = "busy"
        elif (status, command["status"], rc, command["exit_code"]) == ("completed", "completed", 0, 0):
            outcome = "observed"
        else:
            raise ValueError("no applicable terminal full-gate observation")
        completed = datetime.fromisoformat(command["completed_at"])
        if completed.tzinfo is None or completed < datetime.fromisoformat(command["started_at"]):
            raise ValueError("invalid command completion time")
        return completed.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S%f"), outcome, run_id

    def publish(self, receipt: dict[str, Any], rc: int, executed: bool) -> None:
        if not executed:
            return
        try:
            self._publish(receipt, rc)
        except _PUBLICATION_ERRORS:
            # Refusals can contain untrusted server text. Keep local output and
            # exit status intact, including when a write response was lost.
            print("verification checkpoint not published or could not be confirmed; see local receipt", file=sys.stderr)

    def _publish(self, receipt: dict[str, Any], rc: int) -> None:
        stamp, outcome, run_id = self.observation(receipt, rc)
        for attempt in range(_MAX_PUBLISH_ATTEMPTS):
            current = Checkpoint.read(self.work_id, self.nonce)
            if (
                current.generation != self.before.generation
                or canonical_identity(current.repo_identity) != canonical_identity(self.before.repo_identity)
                or current.source_revision != self.before.source_revision
                or current.write_scope != self.before.write_scope
            ):
                raise ValueError("checkpoint subject changed")
            record = current.wait_record()
            if not current.allows_observation(record):
                raise ValueError("checkpoint changed during verification")
            # Manual events increment the revision even if they copy the old
            # ref intact. A handoff also changes generation. Neither carries
            # an automatic chain forward.
            anchor = current.revision
            if record and record.generation == current.generation and record.applied == current.revision:
                anchor = record.anchor
            if not anchor <= self.before.revision <= current.revision:
                raise ValueError("checkpoint changed during verification")
            if record and (current.generation, stamp) <= (record.generation, record.stamp):
                return
            if current.revision == ownership.COUNTER_MAX:
                raise ValueError("checkpoint revision exhausted")
            ref = f"verify-full.v2.{current.generation}.{stamp}.{outcome}.{run_id}.{anchor}.{current.revision + 1}"
            try:
                self._write_checkpoint(current, record, outcome, ref)
                return
            except client.WorkloreClientError as exc:
                if exc.code != "version-conflict" or attempt + 1 == _MAX_PUBLISH_ATTEMPTS:
                    raise

    def _write_checkpoint(self, current: Checkpoint, record: ObservationRef | None, outcome: str, ref: str) -> None:
        evidence = [
            entry
            for entry in current.evidence_refs
            if record is None
            or entry["ref"] != record.ref
            or entry["kind"] != "receipt"
            or entry["source_revision"] != current.source_revision
        ]
        if len(evidence) >= ownership.EVIDENCE_MAX_ITEMS:
            raise ValueError("no checkpoint evidence capacity")
        evidence.append({"kind": "receipt", "ref": ref, "source_revision": current.source_revision})
        client.ownership_action(
            self.work_id,
            {
                "action": "checkpoint",
                "generation": current.generation,
                "repo_identity": current.repo_identity,
                "source_revision": current.source_revision,
                "write_scope": current.write_scope,
                "next_action": _WAIT if outcome == "busy" else _VERIFY,
                "evidence_refs": evidence,
            },
            if_match=current.revision,
            idempotency_key=ref,
            holder_nonce=self.nonce,
        )


def run(work_id: str, holder_file: Path, target: Path, *, timeout: int, json_output: bool) -> int:
    target = target.expanduser().resolve()
    try:
        bound = OwnedVerification.bind(work_id, holder_file, target)
    except (*_PUBLICATION_ERRORS, ConfigurationError):
        print("verification checkpoint not published: no matching holder checkpoint", file=sys.stderr)
        return 2
    return verification.verify_run(
        target=target,
        commands=[[_GATE]],
        timeout=timeout,
        json_output=json_output,
        on_receipt=bound.publish,
    )
