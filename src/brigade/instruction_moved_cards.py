"""Count the moved cards that still exist for one instruction file (issue #2565).

A moved card carries `archive: never`, so the retire stage never removes one and a file
that keeps receiving appends would keep producing cards. `instruction_trim` bounds that
growth with `MAX_MOVED_CARDS_PER_FILE` and reports `moved_card_cap_reached` when a file
reaches it. The move stage (slice 2 PR A3) must pass `count` to the planner as
`moved_cards`, so the cap takes effect when that stage lands.

Counting reads the card folder, not the journal, so it stays exact after a card is
deleted or a move is undone: a card that no longer exists does not count, and a card
that does not carry this file's `source_file` does not count. Nothing here merges,
compacts or deletes a card, so every decision the journal still records keeps its
before-image and its card and can still be undone byte for byte.

The count fails closed. A missing folder is 0, because no card exists. Every other scan
failure (a permission error, a name that is not a directory, too many open files) returns
`MAX_MOVED_CARDS_PER_FILE`, so the planner reports the cap and creates nothing rather
than growing a folder it cannot read. A symlinked card entry is never counted. A card
folder that is itself a symlink or not a directory also fails closed, and a matching
entry that cannot be read in full, is oversized, is not a regular file or is not UTF-8
counts, because it holds the place.
"""

from __future__ import annotations

import os
from fnmatch import fnmatchcase
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .bounded_read import read_regular_file
from .instruction_inventory import INSPECTION_CEILING
from .instruction_overflow import CARDS_REL
from .instruction_sections import FILE_KEY
from .instruction_trim import MAX_MOVED_CARDS_PER_FILE
from .memory_care_instructions import encode_source, normalize_source

# The tag every card this feature creates carries, and the member that separates a moved
# card from an overflow card. Both must be exact members of the card's `tags` value.
MARKER_TAG = "moved-instructions"
MOVED_TAG = "moved"


def _frontmatter(text: str) -> dict[str, list[str]] | None:
    """The key to values of the one leading frontmatter block, or None when there is none.

    Only physical `key: value` lines are read. A line that continues another is ignored,
    because no field this count needs is written as a block.
    """
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        return None
    fields: dict[str, list[str]] = {}
    for line in lines[1:end]:
        if not line or line[0].isspace() or ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields.setdefault(key.strip().lower(), []).append(value.strip())
    return fields


def _tags(values: list[str]) -> set[str]:
    """The exact tag members of every `tags:` line, in list form (`[a, b]`) or string form (`a, b`)."""
    found: set[str] = set()
    for value in values:
        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1]
        found.update(tag.strip().strip("'\"") for tag in value.split(","))
    return found


def _source(values: list[str]) -> str | None:
    """The `source_file` value, unquoted, or None when it is absent or blank."""
    for value in values:
        value = value.strip().strip("'\"")
        if value:
            return value
    return None


def is_moved_card(text: str, *, source_name: str) -> bool:
    """Whether `text` is a moved card this feature created for the file named by `source_name`.

    `source_file` is compared in its POSIX form without a leading `./` and without a case
    change, the form `card_bytes` writes after this change. A raw backslash path written
    by hand compares the same way.
    """
    fields = _frontmatter(text)
    if fields is None:
        return False
    tags = _tags(fields.get("tags", []))
    if MARKER_TAG not in tags or MOVED_TAG not in tags:
        return False
    stored = _source(fields.get("source_file", []))
    return stored is not None and normalize_source(stored) == encode_source(source_name)


def _occupying_sources(path: Path, source_names: set[str]) -> set[str]:
    """Sources for which this matching entry holds a cap place."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return source_names
    except OSError:
        return source_names
    read = read_regular_file(path, max_bytes=INSPECTION_CEILING, no_follow=True)
    if read.data is None:
        return source_names
    try:
        text = read.data.decode("utf-8")
    except UnicodeDecodeError:
        return source_names
    return {source_name for source_name in source_names if is_moved_card(text, source_name=source_name)}


@dataclass(frozen=True)
class FolderScan:
    moved_counts: dict[tuple[str, str], int]
    overflow_cards: dict[str, tuple[str, ...]]


def scan(target: Path, sources: Iterable[tuple[str, str]], *, overflow_keys: Iterable[str] = ()) -> FolderScan:
    """Count moved-card sources and list pending-card candidates in one folder traversal.

    Unreadable matching entries hold a place for every requested source with that key, as
    they did in ``count``. Folder-level scan failures fail closed for every valid key.
    Counts saturate at the cap; card contents are not read after their pairs reach it.
    Overflow names use the same fnmatch semantics as the former ``Path.glob`` lookup.
    """
    requested = set(sources)
    grouped: dict[str, set[str]] = {}
    for file_key, source_name in requested:
        if FILE_KEY.fullmatch(file_key) is not None:
            grouped.setdefault(file_key, set()).add(source_name)
    result = {pair: 0 for pair in requested}
    capped = {pair: MAX_MOVED_CARDS_PER_FILE if pair[0] in grouped else 0 for pair in requested}
    overflow_key_set = set(overflow_keys)
    overflow_cards: dict[str, list[str]] = {key: [] for key in overflow_key_set}
    empty_scan = FolderScan(result, {key: () for key in overflow_key_set})
    scan_keys = set(grouped) | overflow_key_set
    if not scan_keys:
        return empty_scan

    folder = target / CARDS_REL
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return empty_scan
    except OSError:
        return FolderScan(capped, empty_scan.overflow_cards)

    linked_folder = stat.S_ISLNK(info.st_mode)
    trusted_folder = not linked_folder and stat.S_ISDIR(info.st_mode)
    if not trusted_folder and not linked_folder:
        return FolderScan(capped, empty_scan.overflow_cards)

    moved_patterns = {key: re.compile(rf"^{re.escape(key)}--[a-z0-9-]+\.md$") for key in grouped}
    scan_prefixes = tuple(f"{key}--" for key in scan_keys)
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not any(entry.name.startswith(prefix) for prefix in scan_prefixes):
                    continue

                for key in overflow_key_set:
                    if fnmatchcase(entry.name, f"{key}--overflow-*.md"):
                        try:
                            if entry.is_file():
                                overflow_cards[key].append(f"memory/cards/instructions/{entry.name}")
                        except OSError:
                            pass

                if not trusted_folder or entry.is_symlink():
                    continue  # counts never trust a linked folder or card
                # One entry can belong to more than one requested key, so count each match.
                for file_key, pattern in moved_patterns.items():
                    if pattern.match(entry.name) is None:
                        continue
                    active_sources = {
                        source_name
                        for source_name in grouped[file_key]
                        if result[(file_key, source_name)] < MAX_MOVED_CARDS_PER_FILE
                    }
                    if not active_sources:
                        continue
                    for source_name in _occupying_sources(folder / entry.name, active_sources):
                        pair = (file_key, source_name)
                        result[pair] = min(result[pair] + 1, MAX_MOVED_CARDS_PER_FILE)

                if not overflow_key_set and all(
                    result[pair] >= MAX_MOVED_CARDS_PER_FILE for pair in requested if pair[0] in grouped
                ):
                    break
    except FileNotFoundError:
        return FolderScan(capped, empty_scan.overflow_cards) if linked_folder else empty_scan
    except OSError:
        return FolderScan(capped, empty_scan.overflow_cards)
    return FolderScan(capped if linked_folder else result, {key: tuple(cards) for key, cards in overflow_cards.items()})


def counts(target: Path, sources: Iterable[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """Moved-card counts for requested sources, using one card-folder traversal."""
    return scan(target, sources).moved_counts


def count(target: Path, *, file_key: str, source_name: str) -> int:
    """Existing moved cards for one instruction file, or the cap when its folder is untrusted."""
    return counts(target, ((file_key, source_name),))[(file_key, source_name)]
