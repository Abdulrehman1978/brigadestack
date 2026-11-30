"""Opaque keyset cursors for the Fleet Hub's small JSON read API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Callable, Sequence
from typing import TypeVar

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500
# Covers the ASCII-escaped JSON envelope for the largest supported claim
# target and the four bounded session-key fields, plus the HMAC and base64.
_CURSOR_MAX_CHARS = 16_384
_VERSION = 1

T = TypeVar("T")


class PagingError(ValueError):
    """The caller supplied an invalid page size or cursor."""


def page_size(params: dict[str, list[str]]) -> int:
    values = params.get("limit")
    if values is None:
        return DEFAULT_PAGE_SIZE
    if len(values) != 1:
        raise PagingError("limit must be specified once")
    try:
        value = int(values[0])
    except (TypeError, ValueError):
        raise PagingError("limit must be an integer") from None
    if value < 1 or value > MAX_PAGE_SIZE:
        raise PagingError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    return value


def _signature(secret: str, body: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()


def encode_cursor(secret: str, endpoint: str, include_all: bool, key: Sequence[str]) -> str:
    body = json.dumps(
        {"all": include_all, "endpoint": endpoint, "key": list(key), "v": _VERSION},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(body + _signature(secret, body)).decode("ascii").rstrip("=")


def decode_cursor(
    params: dict[str, list[str]], secret: str, endpoint: str, include_all: bool, *, key_parts: int
) -> tuple[str, ...] | None:
    values = params.get("cursor")
    if values is None:
        return None
    if len(values) != 1 or not 1 <= len(values[0]) <= _CURSOR_MAX_CHARS or not values[0].isascii():
        raise PagingError("invalid cursor")
    raw = values[0]
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        if len(decoded) <= hashlib.sha256().digest_size:
            raise ValueError
        body, supplied = decoded[:-32], decoded[-32:]
        if not hmac.compare_digest(supplied, _signature(secret, body)):
            raise ValueError
        value = json.loads(body)
        key = value["key"]
        if (
            value != {"all": include_all, "endpoint": endpoint, "key": key, "v": _VERSION}
            or not isinstance(key, list)
            or len(key) != key_parts
            or any(not isinstance(part, str) for part in key)
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        raise PagingError("invalid cursor") from None
    return tuple(key)


def page_rows(
    rows: Sequence[T],
    *,
    key: Callable[[T], tuple[str, ...]],
    after: tuple[str, ...] | None,
    limit: int,
    secret: str,
    endpoint: str,
    include_all: bool,
) -> tuple[list[T], str | None]:
    """Sort and seek rows, returning one page and its signed continuation."""
    ordered = sorted(rows, key=key)
    if after is not None:
        ordered = [row for row in ordered if key(row) > after]
    selected = ordered[: limit + 1]
    more = len(selected) > limit
    selected = selected[:limit]
    cursor = encode_cursor(secret, endpoint, include_all, key(selected[-1])) if more and selected else None
    return selected, cursor
