"""Provenance of the installed Brigade distribution."""

from __future__ import annotations

import json
import re
from importlib import metadata
from threading import Lock

from . import __version__

_provenance: dict[str, str | None] | None = None
_provenance_lock = Lock()


def installed_build() -> dict[str, str | None]:
    """Return the build identity recorded in local package metadata."""
    global _provenance
    with _provenance_lock:
        if _provenance is not None:
            return _provenance

        result: dict[str, str | None] = {"version": __version__, "source_commit": None, "source": "unknown"}
        try:
            dist = metadata.distribution("brigadestack")
            version = dist.version
            if isinstance(version, str) and version:
                result["version"] = version
            direct_url = dist.read_text("direct_url.json")
            if direct_url is None:
                result["source"] = "index"
            else:
                payload = json.loads(direct_url)
                if isinstance(payload, dict):
                    if "vcs_info" in payload:
                        vcs = payload["vcs_info"]
                        commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
                        if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
                            result.update(source="vcs", source_commit=commit)
                    elif "dir_info" in payload:
                        directory = payload["dir_info"]
                        if isinstance(directory, dict) and directory.get("editable") is True:
                            result["source"] = "editable"
                    elif isinstance(payload.get("archive_info"), dict):
                        result["source"] = "archive"
        except Exception:
            # Metadata is optional and must not interfere with verification or pushes.
            pass
        _provenance = result
        return result
