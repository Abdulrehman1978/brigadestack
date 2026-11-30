"""CLI coverage for the Codex instruction chain from an explicit cwd."""

from __future__ import annotations

import json

import pytest

from brigade import cli, context_preview
from tests._home import set_home

pytestmark = pytest.mark.skipif(not context_preview._POSIX_NOFOLLOW_SUPPORTED, reason="preview requires POSIX")


@pytest.mark.parametrize("json_output", [False, True])
def test_doctor_reports_configured_chain_in_loading_order(tmp_path, monkeypatch, capsys, json_output):
    home = set_home(monkeypatch, tmp_path / "home")
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (codex_home / "config.toml").write_text(
        'project_doc_max_bytes = 5\nproject_doc_fallback_filenames = ["GUIDE.md", "TEAM.md"]\n',
        encoding="utf-8",
    )
    (codex_home / "AGENTS.md").write_bytes(b"user instructions")
    (codex_home / "AGENTS.override.md").write_bytes(b" ")
    repo = tmp_path / "checkout"
    cwd = repo / "src" / "intermediate" / "leaf"
    cwd.mkdir(parents=True)
    (repo / ".git").write_bytes(b"gitdir: ../unrelated")
    (repo / "AGENTS.md").write_bytes(b"ignored project instructions")
    (repo / "AGENTS.override.md").write_bytes("éé".encode())
    (repo / "src" / "TEAM.md").write_bytes(b"team")
    (cwd / "AGENTS.md").write_bytes(b"leaf")
    (tmp_path / "AGENTS.md").write_bytes(b"outside target")
    (repo / ".brigade").mkdir()
    (repo / ".brigade" / "memory-care.toml").write_bytes(b"[instruction_staleness]\nbyte_budget = 3\n")

    args = ["doctor", "--harness", "codex", "--target", str(repo), "--cwd", str(cwd)]
    cli.main([*args, "--json"] if json_output else args)
    output = capsys.readouterr().out
    if json_output:
        rows = json.loads(output)["checks"]
        row = next(row for row in rows if row["name"] == "instruction-chain: codex")
        assert row["status"] == "WARN"
        detail = row["detail"]
    else:
        detail = next(line for line in output.splitlines() if "instruction-chain: codex" in line)
    order = [
        'user "AGENTS.override.md"',
        'user "AGENTS.md"',
        'project "AGENTS.override.md"',
        'project "src/TEAM.md"',
        'project "src/intermediate/leaf/AGENTS.md"',
    ]
    offsets = [detail.index(label) for label in order]
    assert offsets == sorted(offsets)
    assert "project selected 12 bytes" in detail
    assert "user selected 18 bytes" in detail
    assert "consumed 5 bytes" in detail
    assert "cumulative 8 bytes" in detail
    assert "truncated" in detail
    assert "cap_exhausted" in detail
    assert "cap source user-base-config" in detail
    assert "fallback source user-base-config" in detail
    assert "Brigade advisory budget 3 bytes" in detail
    assert "[instruction_staleness].byte_budget" in detail
    assert "installed Codex version unverified" in detail
    assert "actual_session_observed: false" in detail
    assert "user instructions" not in detail
    assert "outside target" not in detail
    assert (repo / "AGENTS.override.md").read_bytes() == "éé".encode()


def test_doctor_explicit_cwd_shows_success_and_default_sources(tmp_path, monkeypatch, capsys):
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    cli.main(["doctor", "--harness", "codex", "--cwd", "."])
    detail = next(line for line in capsys.readouterr().out.splitlines() if "instruction-chain: codex" in line)
    assert "no user instruction files selected" in detail
    assert "no project instruction files selected" in detail
    assert "cap source default-assumption" in detail
    assert "fallback source default-assumption" in detail
    assert "brigade.budgets.DEFAULT_LIMIT_BYTES" in detail


def test_doctor_zero_project_cap_still_reports_user_override(tmp_path, monkeypatch, capsys):
    home = set_home(monkeypatch, tmp_path / "home")
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (codex_home / "config.toml").write_bytes(b"project_doc_max_bytes = 0\n")
    (codex_home / "AGENTS.override.md").write_bytes(b"user override")
    (codex_home / "AGENTS.md").write_bytes(b"ignored")
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_bytes(b"disabled project")

    cli.main(["doctor", "--harness", "codex", "--target", str(repo), "--cwd", str(repo), "--json"])
    rows = json.loads(capsys.readouterr().out)["checks"]
    detail = next(row["detail"] for row in rows if row["name"] == "instruction-chain: codex")
    assert 'user "AGENTS.override.md" 13 bytes' in detail
    assert 'user "AGENTS.md"' not in detail
    assert 'project "AGENTS.md"' not in detail
    assert "project instruction loading disabled" in detail


def test_doctor_refuses_cwd_outside_target(tmp_path, monkeypatch, capsys):
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AGENTS.md").write_bytes(b"unrelated instructions")

    cli.main(["doctor", "--harness", "codex", "--target", str(repo), "--cwd", str(outside), "--json"])
    rows = json.loads(capsys.readouterr().out)["checks"]
    row = next(row for row in rows if row["name"] == "instruction-chain: codex")
    assert row["status"] == "MANUAL"
    assert "cwd_outside_scope" in row["detail"]
    assert str(outside) not in row["detail"]
    assert '"AGENTS.md"' not in row["detail"]


def test_doctor_honors_configured_project_root_marker(tmp_path, monkeypatch, capsys):
    home = set_home(monkeypatch, tmp_path / "home")
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (codex_home / "config.toml").write_bytes(b'project_root_markers = [".project"]\n')
    repo = tmp_path / "checkout"
    project = repo / "project"
    cwd = project / "leaf"
    cwd.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "AGENTS.md").write_bytes(b"outside chosen project root")
    (project / ".project").touch()
    (project / "AGENTS.md").write_bytes(b"project")
    (cwd / "AGENTS.md").write_bytes(b"leaf")

    cli.main(["doctor", "--harness", "codex", "--target", str(repo), "--cwd", str(cwd), "--json"])
    rows = json.loads(capsys.readouterr().out)["checks"]
    row = next(row for row in rows if row["name"] == "instruction-chain: codex")
    assert row["status"] == "OK"
    assert "root marker source user-base-config" in row["detail"]
    assert 'project "project/AGENTS.md" 7 bytes' in row["detail"]
    assert 'project "project/leaf/AGENTS.md" 4 bytes' in row["detail"]
    assert 'project "AGENTS.md"' not in row["detail"]


@pytest.mark.parametrize("explicit_target", [False, True])
def test_doctor_nested_launch_respects_project_boundary(tmp_path, monkeypatch, capsys, explicit_target):
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "checkout"
    leaf = repo / "leaf"
    leaf.mkdir(parents=True)
    (repo / ".git").write_bytes(b"gitdir: ../common")
    (repo / "AGENTS.md").write_bytes(b"root")
    (leaf / "AGENTS.md").write_bytes(b"leaf")
    monkeypatch.chdir(leaf)

    args = ["doctor", "--harness", "codex", "--cwd", ".", "--json"]
    cli.main([*args, "--target", "."] if explicit_target else args)
    payload = json.loads(capsys.readouterr().out)
    row = next(row for row in payload["checks"] if row["name"] == "instruction-chain: codex")
    if explicit_target:
        assert payload["target"] == str(leaf)
        assert row["status"] == "MANUAL"
        assert "root_outside_scope_or_unknown" in row["detail"]
    else:
        assert payload["target"] == str(repo)
        assert row["status"] == "OK"
        assert 'project "AGENTS.md" 4 bytes' in row["detail"]
        assert 'project "leaf/AGENTS.md" 4 bytes' in row["detail"]


def test_doctor_rejects_symlink_before_cwd_parent_component(tmp_path, monkeypatch, capsys):
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    (repo / "leaf").mkdir()
    (repo / "leaf" / "AGENTS.md").write_bytes(b"wrong lexical chain")
    other = tmp_path / "sibling"
    (other / ".git").mkdir(parents=True)
    (other / "nested").mkdir()
    (other / "leaf").mkdir()
    (other / "leaf" / "AGENTS.md").write_bytes(b"outside target")
    (repo / "link").symlink_to(other / "nested", target_is_directory=True)
    monkeypatch.chdir(repo)

    cli.main(["doctor", "--harness", "codex", "--target", ".", "--cwd", "link/../leaf", "--json"])
    rows = json.loads(capsys.readouterr().out)["checks"]
    row = next(row for row in rows if row["name"] == "instruction-chain: codex")
    assert row["status"] == "MANUAL"
    assert "cwd_parent_component_not_evaluated" in row["detail"]
    assert "leaf/AGENTS.md" not in row["detail"]


def test_doctor_warns_on_truncated_whitespace_prefix(tmp_path, monkeypatch, capsys):
    home = set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_bytes(b"project_doc_max_bytes = 3\n")
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_bytes(b"   instructions")
    monkeypatch.chdir(repo)

    cli.main(["doctor", "--harness", "codex", "--cwd", ".", "--json"])
    rows = json.loads(capsys.readouterr().out)["checks"]
    row = next(row for row in rows if row["name"] == "instruction-chain: codex")
    assert row["status"] == "WARN"
    assert "truncated" in row["detail"]
    assert "retained whitespace prefix 3 bytes" in row["detail"]
    assert "consumed 0 bytes" in row["detail"]


def test_doctor_full_hint_keeps_codex_scope(tmp_path, monkeypatch, capsys):
    import shlex

    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "checkout with spaces"
    leaf = repo / "leaf with spaces"
    leaf.mkdir(parents=True)
    (repo / ".git").mkdir()
    (leaf / "AGENTS.md").write_bytes(b"leaf")
    monkeypatch.chdir(repo)

    cli.main(["doctor", "--harness", "codex", "--target", str(repo), "--cwd", leaf.name])
    output = capsys.readouterr().out
    footer = next(line for line in output.splitlines() if "to show all checks" in line)
    _, command, _ = footer.split("`")
    argv = shlex.split(command)
    assert argv == ["brigade", "doctor", "--full", "--harness", "codex", "--target", str(repo), f"--cwd={leaf.name}"]

    cli.main(argv[1:])
    assert 'project "leaf with spaces/AGENTS.md" 4 bytes' in capsys.readouterr().out
