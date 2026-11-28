"""Bounded cursor-page transport for Fleet Hub JSON reads."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable
from typing import Any

PAGE_SIZE = 100
MAX_PAGES = 1000


def fetch_hub_read_pages(
    *,
    hub: str,
    token: str,
    path: str,
    include_all: bool,
    collection: str,
    what: str,
    open_hub: Callable[..., Any],
    request_factory: Callable[..., Any],
    timeout: float,
    error_type: type[Exception],
    bounded_reader: Callable[..., bytes],
    response_limit: int | None = None,
    redact_error_detail: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch every cursor page while bounding requests and aggregate bytes."""
    rows: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    total_bytes = 0
    cursor: str | None = None
    first_payload: dict[str, Any] = {}
    for page_number in range(MAX_PAGES):
        params = {"limit": str(PAGE_SIZE)}
        if include_all:
            params["all"] = "1"
        if cursor is not None:
            params["cursor"] = cursor
        url = f"{hub.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
        request = request_factory(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with open_hub(request, timeout=timeout) as response:
                raw = (
                    response.read()
                    if response_limit is None
                    else bounded_reader(response, limit=response_limit - total_bytes)
                )
                if response_limit is not None:
                    total_bytes += len(raw)
                payload = json.loads(raw.decode("utf-8"))
        except error_type:
            raise
        except Exception as exc:
            detail = type(exc).__name__ if redact_error_detail else str(exc)
            raise error_type(f"fleet hub {what} failed: {detail}") from exc

        if not isinstance(payload, dict):
            raise error_type(f"fleet hub {what} response was not an object")
        if page_number == 0:
            first_payload = payload
        page_rows = payload.get(collection)
        if not isinstance(page_rows, list):
            raise error_type(f"fleet hub {what} response did not contain a {collection} list")
        rows.extend(page_rows)

        next_cursor = payload.get("next_cursor")
        if next_cursor is None:
            return rows, first_payload
        if not isinstance(next_cursor, str) or not next_cursor:
            raise error_type(f"fleet hub {what} returned an invalid pagination cursor")
        if next_cursor in seen_cursors:
            raise error_type(f"fleet hub {what} pagination cursor repeated")
        seen_cursors.add(next_cursor)
        if page_number + 1 == MAX_PAGES:
            break
        cursor = next_cursor
    raise error_type(f"fleet hub {what} exceeded the {MAX_PAGES}-page limit")
