"""Shared fixtures and helpers for clone-local push-gate tests."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from brigade.cli import main
from brigade.work_cmd import push_gate_hook
from tests.test_pre_push_hook import HELPER_TIMEOUT_SECONDS
from tests.test_verify_push import (
    _git,
    _line,
)


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("BRIGADE_NO_UPDATE_CHECK", "1")


def _gate(target, *args):
    return main(["work", "verify", "push-gate", *args, "--target", str(target)])


def _path_with_brigade():
    return str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]


def _log_rows(repo):
    log = repo / ".git" / "brigade" / "push-gate.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def _assert_subprocess_budget(repo, result):
    log = repo / ".git" / "brigade" / "push-gate.jsonl"
    timeout = next((row for row in _log_rows(repo) if row["reason"] == "check_timeout"), None) if log.exists() else None
    if timeout:
        message = f"Push gate check_timeout after {timeout['duration_ms']} ms (two-second evaluation budget)"
        if sys.platform == "win32":
            pytest.skip(f"Windows infrastructure timeout: {message}")
        pytest.fail(f"{message}: {result.stderr}")
    return result


def _push_with_verdict(repo):
    result = subprocess.run(
        ["git", "push", "origin", "main"], cwd=repo, capture_output=True, text=True, timeout=HELPER_TIMEOUT_SECONDS
    )
    return _assert_subprocess_budget(repo, result)


def _evaluate_hook(repo, tip, mode, monkeypatch, capsys):
    _git(repo, "config", "--local", "brigade.pushGate", mode)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_line(tip, "refs/heads/main") + "\n"))
    code = push_gate_hook.run(hook_v2=True)
    return code, capsys.readouterr().err


def _bare_remote(repo):
    remote = repo.with_name(f"{repo.name}-remote.git")
    _git(repo, "init", "--bare", str(remote))
    _git(repo, "remote", "set-url", "origin", str(remote))
