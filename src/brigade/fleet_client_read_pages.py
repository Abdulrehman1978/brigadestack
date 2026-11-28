"""Bounded cursor-page transport for Fleet Hub JSON reads."""

from __future__ import annotations

import json
import math
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

PAGE_SIZE = 100
MAX_PAGES = 1000
DEFAULT_TOTAL_TIMEOUT_SECONDS = 30.0


def read_bounded_response(response: object, *, limit: int) -> bytes:
    """Read at most the remaining aggregate response budget plus a sentinel byte."""
    from .fleet_client import FleetClientError

    reader = getattr(response, "read", None)
    if reader is None:
        raise FleetClientError("fleet hub sessions response could not be read")
    try:
        data = reader(limit + 1)
    except TypeError as exc:
        raise FleetClientError("fleet hub sessions response does not support bounded reads") from exc
    if not isinstance(data, (bytes, bytearray)):
        raise FleetClientError("fleet hub sessions response was not bytes")
    if len(data) > limit:
        raise FleetClientError("fleet hub sessions response exceeded the size limit")
    return bytes(data)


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
    deadline_runner: Callable[..., Any],
    total_timeout_seconds: float = DEFAULT_TOTAL_TIMEOUT_SECONDS,
    response_limit: int | None = None,
    redact_error_detail: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch every cursor page while bounding requests and aggregate bytes."""
    if not math.isfinite(total_timeout_seconds) or total_timeout_seconds <= 0:
        raise error_type("fleet read total timeout must be a finite positive number")
    deadline = time.monotonic() + total_timeout_seconds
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
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise error_type(f"fleet hub {what} read exceeded its {total_timeout_seconds:g}-second deadline")

        def read_page(request=request, remaining=remaining, total_bytes=total_bytes) -> tuple[dict[str, Any], int]:
            with open_hub(request, timeout=remaining) as response:
                raw = (
                    response.read()
                    if response_limit is None
                    else bounded_reader(response, limit=response_limit - total_bytes)
                )
                return json.loads(raw.decode("utf-8")), len(raw)

        try:
            payload, page_bytes = deadline_runner(read_page, timeout=remaining)
            if response_limit is not None:
                total_bytes += page_bytes
        except TimeoutError as exc:
            raise error_type(f"fleet hub {what} read exceeded its {total_timeout_seconds:g}-second deadline") from exc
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
            if time.monotonic() >= deadline:
                raise error_type(f"fleet hub {what} read exceeded its {total_timeout_seconds:g}-second deadline")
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
