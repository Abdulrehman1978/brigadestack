"""Bridge a live holder's exact full-gate receipt to a bounded Worklore checkpoint."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from typing import Any

from .. import localio, receipt_json, worklore_client as client, worklore_ownership as ownership
from ..worklore_campaigns import canonical_identity
from ..dot.transport import ConfigurationError, load_hub_token_file
from ..worklore_validate import WorkloreValidationError, safe_text
from . import helpers, verification, verify_argv_files, verify_ci, verify_gate, verify_receipt_details

_GATE = "./scripts/verify"
_VERIFY = {"kind": "verify", "resume_condition": ""}
_WAIT = {
    "kind": "blocked",
    "resume_condition": "Retry the local full verification gate when a local verification slot is available.",
}
_RUN_ID = r"[0-9]{8}-[0-9]{6}-work-verify-[0-9a-f]{6}"
_COUNTER = r"[1-9][0-9]{0,9}"
_OBSERVATION = rf"({_COUNTER})\.([0-9]{{20}})\.(busy|observed)\.({_RUN_ID})"
_LEGACY_REF = re.compile(rf"verify-full\.v1\.{_OBSERVATION}")
_REF = re.compile(rf"verify-full\.v2\.{_OBSERVATION}\.({_COUNTER})\.({_COUNTER})")
_MAX_PUBLISH_ATTEMPTS = 3
_PENDING_MESSAGE = "verification checkpoint not published or could not be confirmed; see local receipt"
_PUBLICATION_ERRORS = (
    client.FleetClientError,
    WorkloreValidationError,
    ValueError,
    OSError,
    KeyError,
    TypeError,
    RecursionError,
    HTTPException,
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
    run_id: str
    anchor: int = 0
    applied: int = 0

    @classmethod
    def parse(cls, ref: str) -> ObservationRef | None:
        if match := _REF.fullmatch(ref):
            generation, stamp, outcome, run_id, anchor, applied = match.groups()
            if int(anchor) < int(applied):
                return cls(int(generation), stamp, outcome, ref, run_id, int(anchor), int(applied))
        if match := _LEGACY_REF.fullmatch(ref):
            generation, stamp, outcome, run_id = match.groups()
            return cls(int(generation), stamp, outcome, ref, run_id)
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
        return cls.from_response(client.get_ownership(work_id, holder_nonce=nonce))

    @classmethod
    def from_response(cls, response: dict[str, Any]) -> Checkpoint:
        raw = response["ownership"]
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

    def same_subject(self, other: Checkpoint) -> bool:
        return (
            self.generation == other.generation
            and canonical_identity(self.repo_identity) == canonical_identity(other.repo_identity)
            and self.source_revision == other.source_revision
            and self.write_scope == other.write_scope
        )

    def observation_anchor(self, record: ObservationRef | None) -> int:
        # A manual event advances the revision even when it copies a ref.
        if record and record.generation == self.generation and record.applied == self.revision:
            return record.anchor
        return self.revision


@dataclass(frozen=True)
class OwnedVerification:
    work_id: str
    nonce: str = field(repr=False)
    target: Path
    before: Checkpoint
    tree: str
    anchor: int

    @classmethod
    def bind(cls, work_id: str, holder_file: Path, target: Path) -> OwnedVerification:
        work_id = safe_text(work_id, "work_id", max_len=128)
        nonce = load_hub_token_file(holder_file)
        ownership.nonce_hash(nonce)
        before = Checkpoint.read(work_id, nonce)
        record = before.wait_record()
        if not before.allows_observation(record):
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
        return cls(work_id, nonce, target, before, git[1], before.observation_anchor(record))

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
            or receipt.get("tree_stable") is False
            or receipt.get("bookkeeping_error")
            or receipt["digests"]["receipt_sha256"] != localio.canonical_json_digest(receipt, exclude_keys={"digests"})
            or receipt["path"] != str(run_dir)
            or receipt.get("reused_from")
            or receipt["planned_commands"] != [_GATE]
            or receipt_json.read(run_dir / "receipt.json") != receipt
            or verify_ci._head_identity(self.target) != (self.before.source_revision, self.tree)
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

    @property
    def intent_name(self) -> str:
        work_key = sha256(self.work_id.encode()).hexdigest()
        return f"owned-verify-{work_key}.json"

    def intent_fields(self) -> dict[str, Any]:
        return {
            "version": 1,
            "work_id": self.work_id,
            "generation": self.before.generation,
            "repo_identity": canonical_identity(self.before.repo_identity),
            "source_revision": self.before.source_revision,
            "write_scope": self.before.write_scope,
            "tree": self.tree,
            "anchor": self.anchor,
        }

    def read_intent(self, path: Path, record: ObservationRef | None) -> PublicationIntent | None:
        try:
            intent = receipt_json.read(path)
        except FileNotFoundError:
            return None
        if not isinstance(intent, dict) or any(intent.get(key) != value for key, value in self.intent_fields().items()):
            return None
        revision = ownership._integer(intent["revision"], minimum=1)
        if not self.anchor <= revision <= self.before.revision:
            return None
        run_id = path.parent.name
        if not re.fullmatch(_RUN_ID, run_id) or type(intent["pending"]) is not bool:
            raise ValueError("invalid publication intent")
        if not intent["pending"] and (record is None or record.run_id != run_id):
            return None
        receipt = receipt_json.read(path.with_name("receipt.json"))
        if (
            receipt["run_id"] != run_id
            or intent["run_id"] != run_id
            or localio.canonical_json_digest(receipt) != intent["receipt_digest"]
        ):
            raise ValueError("publication intent does not match its receipt")
        original = replace(self, before=replace(self.before, revision=revision))
        stamp, _, _ = original.observation(receipt, 0)
        return PublicationIntent(original, path, intent, receipt, stamp, run_id)

    def recover(self, *, json_output: bool) -> bool:
        record = self.before.wait_record()
        root = helpers._verify_runs_root(self.target)
        # Intents follow local receipt retention. Delivery retries do not
        # create another receipt or replace the original completion time.
        candidates = []
        for path in root.glob(f"*/{self.intent_name}"):
            intent = self.read_intent(path, record)
            if intent is None:
                continue
            confirmed = intent.bound._confirmed(self.before, intent.stamp, intent.run_id)
            if not intent.data["pending"]:
                # On ordinary reuse, keep honoring the latest local gate result.
                latest = verification._latest_verify_receipt(self.target)
                if (
                    not confirmed
                    or latest is None
                    or latest.get("commands") != intent.receipt["commands"]
                    or not self.reusable(latest)
                ):
                    continue
            elif (
                not confirmed and record and (self.before.generation, intent.stamp) <= (record.generation, record.stamp)
            ):
                continue
            candidates.append(intent)
        if not candidates:
            return False
        intent = max(candidates, key=lambda candidate: (candidate.stamp, candidate.run_id))
        if not self.reusable(intent.receipt):
            raise ValueError("original receipt does not meet current reuse policy")
        intent.bound._publish(intent.stamp, "observed", intent.run_id)
        if intent.data["pending"]:
            intent.acknowledge()
        if json_output:
            print(json.dumps(intent.receipt, indent=2, sort_keys=True))
        else:
            print(f"verification checkpoint confirmed for original run: {intent.run_id}")
            print(f"receipt: {intent.path.with_name('receipt.json')}")
        return True

    def reusable(self, receipt: dict[str, Any]) -> bool:
        reusable, _ = verify_argv_files.reusable_receipt(self.target, [[_GATE]], [_GATE], self.tree, receipt)
        return reusable and verify_gate.reuse_gating(self.target, receipt, current_tree=self.tree) is not None

    def publish(self, receipt: dict[str, Any], rc: int, executed: bool) -> int:
        try:
            if not executed:
                if rc == 0:
                    raise ValueError("reused receipt has no confirmed ownership publication")
                return rc
            stamp, outcome, run_id = self.observation(receipt, rc)
            if outcome == "busy":
                self._publish(stamp, outcome, run_id)
                return rc
            path = helpers._verify_runs_root(self.target) / run_id / self.intent_name
            intent = self.intent_fields() | {
                "revision": self.before.revision,
                "run_id": run_id,
                "receipt_digest": localio.canonical_json_digest(receipt),
                "pending": True,
            }
            publication = PublicationIntent(self, path, intent, receipt, stamp, run_id)
            localio.write_json(path, intent)
            self._publish(stamp, outcome, run_id)
            publication.acknowledge()
        except _PUBLICATION_ERRORS:
            # Refusals can contain untrusted server text.
            print(_PENDING_MESSAGE, file=sys.stderr)
            return rc or 2
        return rc

    def _confirmed(self, current: Checkpoint, stamp: str, run_id: str) -> bool:
        record = current.wait_record()
        return (
            self.before.same_subject(current)
            and record is not None
            and record.generation == current.generation
            and self.anchor == record.anchor <= self.before.revision < record.applied == current.revision
            and (record.stamp, record.outcome, record.run_id) == (stamp, "observed", run_id)
            and current.next_action == _VERIFY
        )

    def _publish(self, stamp: str, outcome: str, run_id: str) -> None:
        for attempt in range(_MAX_PUBLISH_ATTEMPTS):
            current = Checkpoint.read(self.work_id, self.nonce)
            if not self.before.same_subject(current):
                raise ValueError("checkpoint subject changed")
            if outcome == "observed" and self._confirmed(current, stamp, run_id):
                return
            record = current.wait_record()
            if not current.allows_observation(record):
                raise ValueError("checkpoint changed during verification")
            anchor = current.observation_anchor(record)
            if not self.anchor == anchor <= self.before.revision <= current.revision:
                raise ValueError("checkpoint changed during verification")
            if record and (current.generation, stamp) <= (record.generation, record.stamp):
                if outcome == "observed":
                    raise ValueError("passing observation has been superseded")
                return
            if current.revision == ownership.COUNTER_MAX:
                raise ValueError("checkpoint revision exhausted")
            ref = f"verify-full.v2.{current.generation}.{stamp}.{outcome}.{run_id}.{anchor}.{current.revision + 1}"
            try:
                self._write_checkpoint(current, record, outcome, ref)
            except client.WorkloreClientError as exc:
                if exc.code != "version-conflict" or attempt + 1 == _MAX_PUBLISH_ATTEMPTS:
                    raise
                continue
            if outcome == "observed" and not self._confirmed(Checkpoint.read(self.work_id, self.nonce), stamp, run_id):
                raise ValueError("current checkpoint did not confirm receipt")
            return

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
        response = client.ownership_action(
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
        expected = replace(
            current,
            revision=current.revision + 1,
            next_action=_WAIT if outcome == "busy" else _VERIFY,
            evidence_refs=evidence,
        )
        if Checkpoint.from_response(response) != expected:
            raise ValueError("checkpoint response did not confirm receipt")


@dataclass(frozen=True)
class PublicationIntent:
    bound: OwnedVerification
    path: Path
    data: dict[str, Any]
    receipt: dict[str, Any]
    stamp: str
    run_id: str

    def acknowledge(self) -> None:
        localio.write_json(self.path, self.data | {"pending": False})


def run(work_id: str, holder_file: Path, target: Path, *, timeout: int, json_output: bool) -> int:
    target = target.expanduser().resolve()
    try:
        bound = OwnedVerification.bind(work_id, holder_file, target)
    except (*_PUBLICATION_ERRORS, ConfigurationError) as exc:
        unavailable = isinstance(exc, (client.FleetClientError, HTTPException)) and not isinstance(
            exc, client.WorkloreClientError
        )
        message = (
            _PENDING_MESSAGE if unavailable else "verification checkpoint not published: no matching holder checkpoint"
        )
        print(message, file=sys.stderr)
        return 2
    try:
        if timeout >= 1 and bound.recover(json_output=json_output):
            return 0
    except _PUBLICATION_ERRORS:
        print(_PENDING_MESSAGE, file=sys.stderr)
        return 2

    publication_rc = 0

    def publish(receipt: dict[str, Any], rc: int, executed: bool) -> None:
        nonlocal publication_rc
        publication_rc = bound.publish(receipt, rc, executed) or 0

    result = verification.verify_run(
        target=target,
        commands=[[_GATE]],
        timeout=timeout,
        json_output=json_output,
        on_receipt=publish,
    )
    return result or publication_rc
