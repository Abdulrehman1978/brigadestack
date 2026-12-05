"""A plan never offers a derived date over an operator's own non-date freshness text."""

from datetime import date

import pytest

from brigade import memory_care_plan as planner
from brigade import memory_cmd as care


TODAY = date(2026, 6, 15)
BLOCKER = "requires-operator-freshness-date"


def plan_item(tmp_path, monkeypatch, dates, enabled):
    monkeypatch.setattr(care, "_today", lambda: TODAY)
    path = tmp_path / "memory/cards/example.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"---\ntopic: example\n{dates}---\nExample fact.\n".encode())
    config_file = care.config_path(tmp_path)
    config_file.parent.mkdir(exist_ok=True)
    config_file.write_text(f"[tend]\nenabled = {str(enabled).lower()}\n", encoding="utf-8")
    config = care._config_or_default(tmp_path)
    issue = {"file": "memory/cards/example.md", "issue_type": "missing-freshness"}
    return planner.plan_item(issue, target=tmp_path, scan_date=TODAY.isoformat(), config=config)


TEXT_CARDS = [
    "last_reviewed: 2026-11-01\nfresh_until: never\n",
    "last_reviewed: 2026-11-01\nfresh_until: junk\n",
    "created: 2026-01-01\nexpires: never\n",
    "last_reviewed: 2026-11-01\nexpires_at: junk\n",
    "last_reviewed: 2026-11-01\nfresh_until: never # note\n",
]


@pytest.mark.parametrize("dates", TEXT_CARDS)
def test_disabled_plan_blocks_non_date_freshness_text(tmp_path, monkeypatch, dates):
    item = plan_item(tmp_path, monkeypatch, dates, enabled=False)
    assert item["blockers"] == [BLOCKER]
    assert "fresh_until" not in item["candidate_fields"]
    assert item["status"] == "blocked"


@pytest.mark.parametrize("dates", TEXT_CARDS)
def test_enabled_plan_matches_disabled_blocker(tmp_path, monkeypatch, dates):
    item = plan_item(tmp_path, monkeypatch, dates, enabled=True)
    assert item["blockers"] == [BLOCKER]
    assert "fresh_until" not in item["candidate_fields"]


def test_disabled_plan_still_derives_when_no_freshness_key(tmp_path, monkeypatch):
    item = plan_item(tmp_path, monkeypatch, "last_reviewed: 2026-11-01\n", enabled=False)
    assert item["blockers"] == []
    assert "fresh_until" in item["candidate_fields"]
