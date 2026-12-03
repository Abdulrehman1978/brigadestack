"""Explicit master roster publication and enrolled retrieval."""

from __future__ import annotations

import errno
import hashlib
import hmac
import http.client
import json
import math
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import fleet_client, fleet_master_roster as roster, fleet_master_roster_cache as cache

CACHE_TTL_SECONDS = 900
_CACHE_SCHEMA = "brigade.fleet_master_roster_cache.v1"
# V1 roster values are ASCII. Allow space for the envelope and cache metadata.
_WIRE_LIMIT = roster.MAX_DOCUMENT_BYTES + 65536
_TIMEOUT = fleet_client.REPORT_TIMEOUT_SECONDS
_OUTAGE_STATUS = {502, 503, 504}
_TRANSIENT_NETWORK = {errno.ECONNREFUSED, errno.ECONNRESET, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT}


@dataclass(frozen=True)
class FetchResult:
    source: str
    reason: str
    roster: dict[str, Any] | None = None
    cache_age_seconds: int | None = None


class _RosterRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_ROSTER_OPENER = urllib.request.build_opener(_RosterRedirectHandler(), urllib.request.ProxyHandler({}))


def _hub_url(hub: str) -> str:
    parsed = urllib.parse.urlsplit(hub)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in hub
        or "#" in hub
        or any(ord(char) <= 32 or ord(char) == 127 for char in hub)
    ):
        raise ValueError("invalid fleet hub URL")
    # Accessing port also rejects a malformed configured port.
    port = parsed.port
    fleet_client._require_encrypted_or_loopback_hub(hub)
    host = parsed.hostname
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}[parsed.scheme]:
        authority += f":{port}"
    return urllib.parse.urlunsplit((parsed.scheme, authority, parsed.path.rstrip("/"), "", ""))


def _encode(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _exchange(
    hub: str, token: str, *, node_id: str | None = None, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    if node_id is not None:
        headers[roster.NODE_HEADER] = node_id
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        hub + roster.HUB_PATH, headers=headers, data=_encode(body) if body is not None else None
    )

    def get() -> dict[str, Any]:
        with _ROSTER_OPENER.open(req, timeout=_TIMEOUT) as response:
            if response.status != 200 or response.geturl() != req.full_url:
                raise ValueError("unexpected master roster response")
            raw = response.read(_WIRE_LIMIT + 1)
        if len(raw) > _WIRE_LIMIT:
            raise ValueError("oversized master roster response")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=roster._object_without_duplicate_keys)
        if not isinstance(value, dict):
            raise ValueError("invalid master roster response")
        return value

    return fleet_client._run_with_deadline(get, timeout=_TIMEOUT)


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z") or len(value) > 32:
        raise ValueError("invalid master roster timestamp")
    stamp = datetime.fromisoformat(value[:-1] + "+00:00")
    if stamp.tzinfo != timezone.utc:
        raise ValueError("invalid master roster timestamp")
    return stamp


def _validate_metadata(value: dict[str, Any], parsed: dict[str, Any]) -> None:
    if (
        type(value.get("revision")) is not int
        or value["revision"] != parsed["revision"]
        or value.get("sha256") != parsed["sha256"]
        or value.get("published_by") != "admin"
    ):
        raise ValueError("invalid master roster metadata")
    _timestamp(value.get("published_at"))


def publish(hub: str, admin_token: str, parsed: dict[str, Any], expected_revision: int) -> dict[str, Any]:
    """Send one CAS request and return only validated publication metadata."""
    if not admin_token:
        raise fleet_client.FleetClientError("a fleet admin credential is required")
    try:
        body = {"expected_revision": expected_revision, "document": roster.canonical_document(parsed)}
        value = _exchange(_hub_url(hub), admin_token, body=body)
        if set(value) != {"revision", "sha256", "published_by", "published_at"}:
            raise ValueError("invalid master roster metadata")
        _validate_metadata(value, parsed)
        return value
    except urllib.error.HTTPError as exc:
        exc.close()
        raise fleet_client.FleetClientError(f"master roster publication refused (HTTP {exc.code})") from None
    except (OSError, ValueError, RecursionError, http.client.HTTPException, fleet_client.FleetClientError):
        raise fleet_client.FleetClientError("master roster publication could not be confirmed") from None


def _validate_read(value: dict[str, Any], node_id: str) -> None:
    if set(value) != {"node_id", "document", "revision", "sha256", "published_by", "published_at"}:
        raise ValueError("invalid master roster response fields")
    if value["node_id"] != node_id or not isinstance(value["document"], dict):
        raise ValueError("invalid master roster audience or document")
    _validate_metadata(value, roster.parse(value["document"]))


def _cache_mac(token: str, record: bytes) -> str:
    return hmac.digest(token.encode("utf-8"), (_CACHE_SCHEMA + "\0").encode("ascii") + record, "sha256").hex()


def _read_cache(
    parent: int, name: str, hub: str, node_id: str, token: str
) -> tuple[dict[str, Any], float, bytes] | None:
    try:
        signed = cache.read(parent, name, limit=_WIRE_LIMIT)
        mac, separator, raw = signed.partition(b"\n")
        if separator != b"\n" or not hmac.compare_digest(mac, _cache_mac(token, raw).encode("ascii")):
            return None
        entry = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(entry, dict)
            or set(entry) != {"schema", "hub", "roster", "cached_at"}
            or entry["schema"] != _CACHE_SCHEMA
            or entry["hub"] != hub
        ):
            return None
        value, cached_at = entry["roster"], entry["cached_at"]
        _validate_read(value, node_id)
        if type(cached_at) not in {int, float} or not math.isfinite(cached_at):
            return None
        age = datetime.now(timezone.utc).timestamp() - cached_at
        return (value, cached_at, signed) if age >= 0 else None
    except (FileNotFoundError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _transient(exc: OSError) -> bool:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN
    return isinstance(reason, (TimeoutError, ConnectionError)) or (
        isinstance(reason, OSError) and reason.errno in _TRANSIENT_NETWORK
    )


def _fetch(
    hub: str,
    node_id: str,
    token: str,
    parent: int,
    name: str,
) -> FetchResult:
    cached = _read_cache(parent, name, hub, node_id, token)
    cache.invalidate(parent, name)
    try:
        value = _exchange(hub, token, node_id=node_id)
        _validate_read(value, node_id)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in {401, 403, 404}:
            reason = "authorization-refused" if exc.code in {401, 403} else "unpublished"
            return FetchResult("local", reason)
        if exc.code not in _OUTAGE_STATUS:
            return FetchResult("local", "hub-refused")
    except OSError as exc:
        if not _transient(exc):
            return FetchResult("local", "transport-refused")
    except (ValueError, RecursionError, http.client.HTTPException):
        return FetchResult("local", "invalid-response")
    else:
        if cached is not None:
            known = cached[0]
            if value["revision"] < known["revision"] or (
                value["revision"] == known["revision"] and value["sha256"] != known["sha256"]
            ):
                return FetchResult("local", "revision-conflict")
        try:
            record = _encode(
                {
                    "schema": _CACHE_SCHEMA,
                    "hub": hub,
                    "roster": value,
                    "cached_at": datetime.now(timezone.utc).timestamp(),
                }
            )
            cache.replace(parent, name, _cache_mac(token, record).encode("ascii") + b"\n" + record)
        except OSError:
            return FetchResult("hub", "cache-unavailable", value)
        return FetchResult("hub", "fetched", value, 0)
    if cached is not None:
        value, cached_at, signed = cached
        age = datetime.now(timezone.utc).timestamp() - cached_at
        if 0 <= age <= CACHE_TTL_SECONDS:
            cache.replace(parent, name, signed)
            return FetchResult("cache", "hub-unavailable", value, int(age))
    return FetchResult("local", "hub-unavailable")


def fetch(hub: str, node_id: str, node_token: str, *, cache_dir: Path) -> FetchResult:
    """Fetch explicitly; local authority stays available when distribution fails."""
    if not node_token or not node_id or node_id == "unknown":
        return FetchResult("local", "enrollment-required")
    try:
        hub = _hub_url(hub)
    except (ValueError, fleet_client.FleetClientError):
        return FetchResult("local", "invalid-hub")
    name = hashlib.sha256(_encode({"hub": hub, "node_id": node_id})).hexdigest() + ".json"
    try:
        with cache.locked(cache_dir, name) as parent:
            return _fetch(hub, node_id, node_token, parent, name)
    except BlockingIOError:
        return FetchResult("local", "cache-busy")
    except OSError:
        return FetchResult("local", "cache-unavailable")
