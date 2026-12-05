"""A card refused at apply time stays out of the receipt mapping and is counted."""

import json

from brigade import memory_care_backfill, memory_cmd


def _card(tmp_path, name):
    path = tmp_path / "memory" / "cards" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntopic: {name}\ntype: fact\nstatus: active\n---\nUseful fact about {name}.\n",
        encoding="utf-8",
    )
    return path


def _receipt(tmp_path):
    receipts = list((tmp_path / ".brigade" / "memory-care" / "backfills").glob("2*.json"))
    assert len(receipts) == 1
    return json.loads(receipts[0].read_text())


def test_a_card_refused_at_apply_time_is_not_mapped_and_is_counted(tmp_path, capsys, monkeypatch):
    first = _card(tmp_path, "alpha")
    second = _card(tmp_path, "beta")
    real = memory_care_backfill._backfill_candidates

    def wrapper(target, config):
        result = real(target, config)
        second.write_text(
            "---\ntopic: beta\ntype: fact\nstatus: active\nlast_reviewed: 2026-11-20\n"
            "fresh_until: 2027-02-18\nfingerprint: by-hand\n"
            "id: card-11111111-1111-4111-8111-111111111111\n---\nUseful fact about beta.\n",
            encoding="utf-8",
        )
        return result

    monkeypatch.setattr(memory_care_backfill, "_backfill_candidates", wrapper)
    assert memory_cmd.backfill(target=tmp_path, apply=True, json_output=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["candidate_count"] == 2
    assert payload["written_count"] == 1
    assert payload["refused_count"] == 1
    receipt = _receipt(tmp_path)
    assert receipt["written_count"] == 1
    assert receipt["refused_count"] == 1
    assert payload["identity_receipt"]["refused_count"] == 1
    for listing in (receipt["identity_mapping"], payload["identity_receipt"]["identity_mapping"]):
        assert [item["file"] for item in listing] == ["memory/cards/alpha.md"]
    assert [item["path"] for item in receipt["mappings"]] == ["memory/cards/alpha.md"]
    assert "id: card-" in first.read_text()
    assert second.read_text().endswith("id: card-11111111-1111-4111-8111-111111111111\n---\nUseful fact about beta.\n")
    assert second.read_text().count("fingerprint:") == 1


def test_an_apply_without_a_refusal_reports_zero_and_maps_every_card(tmp_path, capsys):
    _card(tmp_path, "alpha")
    _card(tmp_path, "beta")
    assert memory_cmd.backfill(target=tmp_path, apply=True, json_output=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["written_count"] == 2
    assert payload["refused_count"] == 0
    receipt = _receipt(tmp_path)
    assert receipt["refused_count"] == 0
    assert [item["file"] for item in receipt["identity_mapping"]] == [
        "memory/cards/alpha.md",
        "memory/cards/beta.md",
    ]


def test_the_printed_output_shows_the_refused_line_and_a_dry_run_reports_zero(tmp_path, capsys):
    _card(tmp_path, "alpha")
    assert memory_cmd.backfill(target=tmp_path, json_output=True) == 0
    assert json.loads(capsys.readouterr().out)["refused_count"] == 0
    assert memory_cmd.backfill(target=tmp_path, apply=True) == 0
    out = capsys.readouterr().out
    assert "written: 1\nrefused: 0\n" in out
