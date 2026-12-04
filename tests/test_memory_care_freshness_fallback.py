"""Freshness repair and reporting for reviewed and created-only cards."""

import json
import os
from datetime import date, datetime, timezone

import pytest

from brigade import memory_care_fixes as fixes
from brigade import memory_care_journal as journal
from brigade import memory_care_plan as planner
from brigade import memory_cmd as care


TODAY = date(2026, 6, 15)


def write_card(target, name, dates):
    path = target / f"memory/cards/{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"---\ntopic: {name}\n{dates}---\nExample fact.\n".encode())
    return path


@pytest.mark.parametrize(
    "dates,settings,expected,source",
    [
        ("last_verified: 2026-01-01\n", "stale_after_days = 60\n", "2026-03-02", "last_reviewed+stale_after_days"),
        ("created: 2026-01-01\n", "", "2026-01-31", "created+created_only_fresh_days"),
        ("created: 2026-01-01\n", "created_only_fresh_days = 45\n", "2026-02-15", "created+created_only_fresh_days"),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_freshness_plan_and_apply(tmp_path, monkeypatch, dates, settings, expected, source, enabled):
    monkeypatch.setattr(care, "_today", lambda: TODAY)
    path = write_card(tmp_path, "example", dates)
    stamp = datetime(2026, 6, 15, tzinfo=timezone.utc).timestamp()
    os.utime(path, (stamp, stamp))
    config_file = care.config_path(tmp_path)
    config_file.parent.mkdir()
    config_file.write_text(f"{settings}[tend]\nenabled = {str(enabled).lower()}\n", encoding="utf-8")
    config = care._config_or_default(tmp_path)
    scan = care._scan_payload(tmp_path, config)
    missing = {issue["issue_type"]: issue for issue in scan["issues"]}
    assert ("missing-reviewed" in missing) == dates.startswith("created:")
    assert missing["missing-freshness"]["safe_autofix_plan"]["blockers"] == []
    plan = planner.plan_payload(tmp_path, config, scan)
    item = next(item for item in plan["items"] if item["issue_type"] == "missing-freshness")
    assert item["candidate_fields"] == {"fresh_until": expected}
    assert item["derivation"] == source
    assert not item["blockers"]
    if enabled:
        applied = fixes.apply_fixes(tmp_path, config, today=TODAY, plan=plan)
        assert applied["applied"] == 1
        assert f"fresh_until: {expected}" in path.read_text(encoding="utf-8")
        assert f"missing-freshness:{source}" in journal.load(tmp_path, applied["decision_ids"][0]).reason


@pytest.mark.parametrize("dates", ["", "created: invalid\n", "last_verified: invalid\ncreated: 2026-01-01\n"])
def test_unusable_freshness_date_is_refused(tmp_path, dates):
    write_card(tmp_path, "example", dates)
    config = care._config_or_default(tmp_path)
    scan = care._scan_payload(tmp_path, config)
    plan = planner.plan_payload(tmp_path, config, scan)
    item = next(item for item in plan["items"] if item["issue_type"] == "missing-freshness")
    assert item["blockers"] == ["requires-operator-freshness-date"]


def test_scan_groups_past_due_created_only_dates(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(care, "_today", lambda: TODAY)
    write_card(tmp_path, "created-a", "created: 2026-01-01\n")
    write_card(tmp_path, "created-b", "created: 2026-01-02\n")
    write_card(tmp_path, "reviewed", "last_verified: 2026-01-01\n")
    write_card(tmp_path, "recorded", "fresh_until: 2026-05-01\n")
    write_card(tmp_path, "due-today", "created: 2026-05-16\n")
    write_card(tmp_path, "future", "created: 2026-06-01\n")

    assert care.scan(target=tmp_path) == 0
    report = capsys.readouterr().out
    assert report.count("Past-due freshness derived from created (2)") == 1
    assert "memory/cards/created-a.md (2026-01-31)" in report
    assert "memory/cards/created-b.md (2026-02-01)" in report
    assert "memory/cards/reviewed.md (2026-04-01)" in report
    assert "memory/cards/recorded.md (2026-05-01)" in report
    assert "memory/cards/due-today.md" not in report
    assert "memory/cards/future.md" not in report

    assert care.scan(target=tmp_path, json_output=True) == 0
    groups = json.loads(capsys.readouterr().out)["past_due_freshness"]
    assert [entry["file"] for entry in groups["created_only"]] == [
        "memory/cards/created-a.md",
        "memory/cards/created-b.md",
    ]


@pytest.mark.parametrize("value", ["0", "-1", "true", '"30"'])
def test_created_only_window_requires_positive_integer(tmp_path, value):
    config_file = care.config_path(tmp_path)
    config_file.parent.mkdir()
    config_file.write_text(f"created_only_fresh_days = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="created_only_fresh_days must be an integer >= 1"):
        care.load_config(tmp_path)


def test_backfill_uses_created_only_window(tmp_path, capsys):
    write_card(tmp_path, "example", "created: 2026-01-01\n")
    assert care.backfill(target=tmp_path, json_output=True) == 0
    item = json.loads(capsys.readouterr().out)["candidates"][0]
    assert item["fresh_until"] == "2026-01-31"
    assert item["derivation"] == "created+created_only_fresh_days"
