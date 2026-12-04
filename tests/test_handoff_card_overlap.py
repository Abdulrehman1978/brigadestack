"""Card-aware lint and ingest against temporary memory workspaces."""

import hashlib
import json
from datetime import date

import pytest

from brigade import ingest
from brigade.card_fingerprint import content_fingerprint
from brigade.cli import main
from tests._handoff_origin_fixtures import requires_automatic_filing, trusted_handoff

TITLE = "Mockbird archive volume capacity"
FACT = "The Mockbird archive volume capacity increased to sixteen units."
CARD_NAME = "archive-capacity.md"
CARD_TEXT = "# Mockbird archive volume capacity\n\nThe volume holds eight units.\n"
FUTURE = "2999-01-01"
EARLIER = "2001-01-01"
RECEIPTS = ".brigade/handoffs/card-match-runs"


@pytest.fixture
def inbox(tmp_path):
    path = tmp_path / ".claude/memory-handoffs"
    path.mkdir(parents=True)
    return path


def card(tmp_path, dates=f"fresh_until: {FUTURE}"):
    path = tmp_path / "memory/cards" / CARD_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntopic: archive capacity\ncategory: test\ntags: [test]\n{dates}\n---\n\n{CARD_TEXT}", encoding="utf-8"
    )
    return path


def handoff(inbox, name="resize.md", *, title=TITLE, fact=FACT, action="no-card", target="", content="", expected=""):
    path = inbox / name
    tail = (
        f"## Target document\n.learnings/LEARNINGS.md\n\n## Suggested document content\n{fact}\n"
        if action == "no-card"
        else f"## Target card\n{target}\n\n{expected}## Suggested card content\n{content}\n"
    )
    path.write_text(
        f"## Type\nfact\n\n## Title\n{title}\n\n## Summary\nCapacity observation.\n\n"
        f"## Durable facts\n{fact}\n\n## Recommended memory action\n{action}\n\n{tail}",
        encoding="utf-8",
    )
    return path


def update(inbox, existing, name="update.md"):
    expected = hashlib.sha256(existing.read_bytes()).hexdigest()
    return handoff(
        inbox,
        name,
        action="update-card",
        target=existing.name,
        content=existing.read_text(encoding="utf-8"),
        expected=f"## Expected card SHA256\n{expected}\n\n",
    )


def lint(tmp_path, capsys, *paths):
    argv = ["handoff", "lint", "--target", str(tmp_path), "--json", *(str(path) for path in paths)]
    code = main(argv)
    return code, json.loads(capsys.readouterr().out)["results"]


def receipt(tmp_path):
    latest = sorted((tmp_path / RECEIPTS).glob("*.json"))[-1]
    return json.loads(latest.read_text(encoding="utf-8"))["card_matches"]


@pytest.mark.parametrize("verb", ["supersedes", "replaces", "corrects", "superseded", "replaced", "corrected"])
def test_named_claim_requires_same_inbox_update(tmp_path, inbox, capsys, verb):
    existing = card(tmp_path)
    path = handoff(inbox, fact=f"This {verb} the old claim in `{CARD_NAME}`.")
    code, rows = lint(tmp_path, capsys, path)
    assert code == 1
    assert any(CARD_NAME in error and "update-card" in error for error in rows[0]["errors"])
    update(inbox, existing)
    assert lint(tmp_path, capsys, path)[0] == 0


def test_supersedes_ordinary_prose(tmp_path, inbox, capsys):
    path = handoff(inbox, fact="This supersedes the earlier capacity estimate.")
    assert lint(tmp_path, capsys, path)[0] == 0


@requires_automatic_filing
def test_overlap_warns_expires_and_is_idempotent(tmp_path, inbox, capsys):
    existing = card(tmp_path)
    path = trusted_handoff(handoff(inbox))
    original = path.read_bytes()
    fingerprint = content_fingerprint(existing.read_text(encoding="utf-8"))
    code, rows = lint(tmp_path, capsys, path)
    assert code == 0
    assert any(CARD_NAME in warning and "update-card" in warning for warning in rows[0]["warnings"])
    assert main(["ingest", "--target", str(tmp_path), "--no-tend", "--route-documents"]) == 0
    assert (inbox / "processed" / path.name).is_file()
    matches = receipt(tmp_path)
    assert matches == [
        {"handoff": path.name, "card": f"memory/cards/{CARD_NAME}", "kind": "overlap", "outcome": "expired"}
    ]
    saved = existing.read_bytes()
    text = saved.decode()
    assert f"fresh_until: {date.today()}" in text
    assert content_fingerprint(text) == fingerprint
    note = next(line for line in text.splitlines() if path.name in line)
    assert "/" not in note and "\\" not in note
    previous_mtime = existing.stat().st_mtime_ns
    path.write_bytes(original)
    trusted_handoff(path)
    assert ingest.run(tmp_path) == 0
    assert existing.read_bytes() == saved
    assert existing.stat().st_mtime_ns == previous_mtime
    assert text.count(path.name) == 1


@pytest.mark.parametrize(
    ("title", "fact", "action"),
    [
        ("Canarybox scratch cache capacity", "Canarybox capacity increased on the scratch disk.", "no-card"),
        ("Mockbird backup spindle resizing", "Mockbird backup spindle capacity increased.", "no-card"),
        ("Mockbird proxy listener restart", "The Mockbird proxy listener restarted.", "no-card"),
        (TITLE, FACT, "create-card"),
        (TITLE, FACT, "update-card"),
    ],
)
def test_same_domain_different_subjects_do_not_match(tmp_path, inbox, capsys, title, fact, action):
    existing = card(tmp_path)
    if action == "update-card":
        path = update(inbox, existing)
    else:
        path = handoff(
            inbox,
            title=title,
            fact=fact,
            action=action,
            target="proxy.md",
            content="---\ntopic: proxy listener\ncategory: test\ntags: [test]\n---\n\nRestart.",
        )
    code, rows = lint(tmp_path, capsys, path)
    assert code == 0
    assert not any(CARD_NAME in warning and "update-card" in warning for warning in rows[0]["warnings"])


@requires_automatic_filing
@pytest.mark.parametrize(
    ("dates", "expected_date_line", "outcome"),
    [
        (f"expires: {FUTURE}", f"expires: {date.today()}", "expired"),
        ("", f"fresh_until: {date.today()}", "expired"),
        (f"fresh_until: {EARLIER}", f"fresh_until: {EARLIER}", "already-expired"),
        ("fresh_until: junk", "fresh_until: junk", "skipped-malformed-date"),
        ("fresh_until:", "fresh_until:", "skipped-malformed-date"),
        (f"fresh_until: {FUTURE}\nlast_verified: junk", f"fresh_until: {FUTURE}", "skipped-malformed-date"),
    ],
)
def test_overlap_date_outcomes(tmp_path, inbox, dates, expected_date_line, outcome):
    existing = card(tmp_path, dates)
    before = existing.read_bytes()
    trusted_handoff(handoff(inbox))
    assert ingest.run(tmp_path) == 0
    text = existing.read_text(encoding="utf-8")
    assert expected_date_line in text.splitlines()
    if dates.startswith("expires:"):
        assert "fresh_until:" not in text
        assert text.count("expires:") == 1
    if outcome == "skipped-malformed-date":
        assert existing.read_bytes() == before
    assert receipt(tmp_path)[0]["outcome"] == outcome


@requires_automatic_filing
def test_two_overlaps_flag_card_without_frontmatter(tmp_path, inbox):
    existing = card(tmp_path)
    existing.write_text(CARD_TEXT, encoding="utf-8")
    trusted_handoff(handoff(inbox, "a-resize.md"))
    trusted_handoff(handoff(inbox, "b-resize.md", fact=FACT + " The volume was checked after the change."))
    assert ingest.run(tmp_path) == 0
    text = existing.read_text(encoding="utf-8")
    assert text.count("fresh_until:") == 1
    assert "a-resize.md" in text and "b-resize.md" in text
    assert [row["outcome"] for row in receipt(tmp_path)] == ["expired", "already-expired"]


@requires_automatic_filing
def test_batch_update_protects_freshness(tmp_path, inbox):
    existing = card(tmp_path)
    trusted_handoff(handoff(inbox, "a-resize.md", fact=f"{FACT} This corrects a claim in `{CARD_NAME}`."))
    trusted_handoff(update(inbox, existing, "z-update.md"))
    stats = ingest.IngestStats()
    assert ingest.ingest_into(source=tmp_path, owner=tmp_path, stats=stats, promote_cards=True) == 0
    assert stats.promoted == 1
    text = existing.read_text(encoding="utf-8")
    assert f"fresh_until: {FUTURE}" in text
    assert "a-resize.md" not in text
    assert {(row["kind"], row["outcome"]) for row in receipt(tmp_path)} == {
        ("overlap", "skipped-update-card"),
        ("supersedes", "recorded"),
    }


@requires_automatic_filing
def test_near_duplicate_only_records_review(tmp_path, inbox, capsys):
    existing = card(tmp_path)
    body = " ".join(f"word{i}" for i in range(100))
    existing.write_text(existing.read_text(encoding="utf-8") + body + "\n", encoding="utf-8")
    before = existing.read_bytes()
    path = trusted_handoff(
        handoff(
            inbox,
            "near.md",
            action="create-card",
            target="new.md",
            content="---\ntopic: new copy\ncategory: test\ntags: [test]\n---\n\n" + CARD_TEXT + body + " extra",
        )
    )
    _, rows = lint(tmp_path, capsys, path)
    assert any(CARD_NAME in warning and "update-card" in warning for warning in rows[0]["warnings"])
    assert ingest.run(tmp_path, promote_cards=True) == 0
    assert existing.read_bytes() == before
    assert any("near-match-proposal" in p.read_text() for p in (tmp_path / "memory/handoff-inbox").glob("*.md"))
    assert receipt(tmp_path) == [
        {
            "handoff": path.name,
            "card": f"memory/cards/{CARD_NAME}",
            "kind": "near-duplicate",
            "outcome": "routed-for-review",
        }
    ]
