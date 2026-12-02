"""Validate read-only, lane-scoped browser readiness evidence."""

from __future__ import annotations

import re
from collections.abc import Mapping

from ..guard.rules import DEFAULT_RULES

_MAX_DIAGNOSTIC_LENGTH = 128
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_MODEL_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]*")
_DIAGNOSTIC_IDENTIFIERS = ("browser_identity", "lane", "owner", "expected_owner", "session_ref", "output_receipt")
_DIAGNOSTIC_STATES = {
    "login_status": frozenset({"authenticated", "unauthenticated", "verification-required", "quota-exhausted"}),
    "mode": frozenset({"deep-research", "standard", "chat"}),
    "collector_status": frozenset({"available", "missing"}),
}
_CREDENTIAL_LABEL = re.compile(r"bearer|cookie|secret|token|authorization|password|credentials?|api[-_]?key", re.I)
_SENSITIVE_DIAGNOSTIC_PATTERNS = tuple(
    re.compile(rule.pattern, rule.flags)
    for rule in DEFAULT_RULES
    if rule.id
    in {"bare-token-prefix", "jwt-token", "private-hostname", "private-ipv4", "loopback-ipv4", "localhost-bare"}
)


def project(raw: object, *, lane: str, requested_model: str | None = None) -> dict[str, object]:
    """Return a stable readiness projection without probing or mutating a browser."""
    evidence = dict(raw) if isinstance(raw, Mapping) else {}
    expected_model = requested_model.strip().casefold() if isinstance(requested_model, str) else ""
    blocker: str | None = None

    if not evidence:
        blocker = "missing-readiness-evidence"
    elif not _nonempty_string(evidence.get("browser_identity")):
        blocker = "ambiguous-browser-profile"
    elif evidence.get("lane") != lane:
        blocker = "wrong-lane"
    elif (
        not _nonempty_string(evidence.get("expected_owner"))
        or not _nonempty_string(evidence.get("owner"))
        or evidence.get("owner") != evidence.get("expected_owner")
    ):
        blocker = "ownership-conflict"
    elif evidence.get("login_status") == "verification-required":
        blocker = "human-verification-required"
    elif evidence.get("login_status") == "quota-exhausted":
        blocker = "provider-quota"
    elif evidence.get("login_status") != "authenticated":
        blocker = "browser-auth"
    elif evidence.get("mode") != "deep-research":
        blocker = "mode-unavailable"
    elif not _nonempty_string(evidence.get("model")) or str(evidence.get("model")).strip().casefold() == "unverified":
        blocker = "unknown-model"
    elif expected_model and str(evidence.get("model")).strip().casefold() != expected_model:
        blocker = "model-mismatch"
    elif evidence.get("collector_status") != "available":
        blocker = "missing-collector"
    elif evidence.get("status") not in (None, "ready", "resumable"):
        blocker = "unknown-readiness-state"
    elif evidence.get("status") == "resumable" and not _nonempty_string(evidence.get("session_ref")):
        blocker = "missing-session-reference"
    elif evidence.get("status") == "resumable" and not _nonempty_string(evidence.get("output_receipt")):
        blocker = "missing-output-receipt"

    status = "resumable" if evidence.get("status") == "resumable" else "ready"
    if blocker is not None:
        status = "unverified" if blocker == "missing-readiness-evidence" else "blocked"

    # Filter only the displayed diagnostics. Readiness above uses the original
    # evidence, including the original ownership and resume comparisons.
    diagnostics: dict[str, object] = {"status": status, "blocker": blocker}
    for key, allowed in _DIAGNOSTIC_STATES.items():
        value = evidence.get(key)
        if isinstance(value, str) and len(value) <= _MAX_DIAGNOSTIC_LENGTH and value in allowed:
            diagnostics[key] = value
    for key in (*_DIAGNOSTIC_IDENTIFIERS, "model"):
        value = evidence.get(key)
        pattern = _MODEL_LABEL if key == "model" else _IDENTIFIER
        if _safe_diagnostic_identifier(value, pattern):
            diagnostics[key] = value
    return diagnostics


def _safe_diagnostic_identifier(value: object, pattern: re.Pattern[str]) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= _MAX_DIAGNOSTIC_LENGTH
        and pattern.fullmatch(value) is not None
        and not _CREDENTIAL_LABEL.search(value)
        and not any(sensitive.search(value) for sensitive in _SENSITIVE_DIAGNOSTIC_PATTERNS)
    )


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def ready(projection: Mapping[str, object]) -> bool:
    return projection.get("status") in {"ready", "resumable"} and projection.get("blocker") is None
