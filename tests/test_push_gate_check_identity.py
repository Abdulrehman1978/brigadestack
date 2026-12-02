"""Required-check receipt identity and coverage through the push gate."""

from __future__ import annotations

import json
import shlex

import pytest

from brigade.work_cmd import push_gate_display

from tests._push_gate import (
    _bare_remote,
    _evaluate_hook,
    _gate,
    _log_rows,
    _path_with_brigade,
    _push_with_verdict,
)
from tests._push_gate import isolated_git as isolated_git
from tests.test_verify_push import (
    CHECK_ENV_NAMES,
    ENV_PREFIX_MESSAGE,
    IDENTITY_WRAPPERS,
    PREFIX,
    SAME_NAME_SPELLINGS,
    SELECTOR,
    SENTINEL_ENV_VALUE,
    SPELLING_WRAPPERS,
    _git,
    _policy,
    _receipt,
    _tree,
)
from tests.test_verify_push import push_repo as push_repo
from tests.test_verify_push import verdict_budget as verdict_budget


@pytest.mark.parametrize("mode", ["warn", "enforce"])
@pytest.mark.parametrize(
    ("later_plan", "indeterminate"),
    [
        ("contradictory", True),
        ("malformed", True),
        ("missing-result", True),
        ("unrelated", False),
        ("legacy", False),
    ],
)
def test_planned_commands_in_hook(push_repo, monkeypatch, capsys, mode, later_plan, indeterminate):
    tip = _policy(push_repo)
    tree = _tree(push_repo)
    _receipt(push_repo, tree)
    required = shlex.join([*PREFIX, SELECTOR])
    later = _receipt(push_repo, tree, second=2, argv=["git", "status"])
    if later_plan != "legacy":
        receipt = json.loads(later.read_text(encoding="utf-8"))
        receipt["planned_commands"] = {
            "contradictory": [required],
            "malformed": required,
            "missing-result": ["git status", required],
            "unrelated": ["git 'status'"],
        }[later_plan]
        later.write_text(json.dumps(receipt), encoding="utf-8")

    code, err = _evaluate_hook(push_repo, tip, mode, monkeypatch, capsys)
    blocked = mode == "enforce" and indeterminate
    assert (code != 0) is blocked
    (row,) = _log_rows(push_repo)
    assert row["result"] == ("indeterminate" if indeterminate else "ok")
    if indeterminate:
        assert "refs/heads/main (indeterminate)" in err
        assert "brigade work verify run" in err or "mv --" in err


@pytest.mark.parametrize("mode", ["warn", "enforce"])
@pytest.mark.parametrize(
    ("argv", "older_pass", "status", "verdict"),
    [
        *(
            ([*wrapper, *PREFIX, SELECTOR], older_pass, status, verdict)
            for wrapper in IDENTITY_WRAPPERS
            for older_pass, status, verdict in [
                (True, "failed", "indeterminate"),
                (True, "timed_out", "indeterminate"),
                (True, "running", "indeterminate"),
                (False, "completed", "rejected"),
                (True, "completed", "ok"),
            ]
        ),
        (["bash", "-c", shlex.join([*PREFIX, SELECTOR])], True, "failed", "indeterminate"),
        (["bash", "-c", shlex.join([*PREFIX, SELECTOR])], False, "completed", "rejected"),
        ([*PREFIX, SELECTOR], False, "completed", "ok"),
        (["ruff", "check", "."], True, "failed", "ok"),
        (["python", "-m", "mypy", "src"], True, "failed", "ok"),
    ],
)
def test_required_check_identity_controls_hook(push_repo, monkeypatch, capsys, mode, argv, older_pass, status, verdict):
    tip = _policy(push_repo)
    tree = _tree(push_repo)
    if older_pass:
        _receipt(push_repo, tree)
    path = _receipt(push_repo, tree, second=2, argv=argv, status=status, passed=int(status == "completed"))
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt["planned_commands"] = [shlex.join(argv)]
    path.write_text(json.dumps(receipt), encoding="utf-8")

    code, err = _evaluate_hook(push_repo, tip, mode, monkeypatch, capsys)
    blocked = mode == "enforce" and verdict != "ok"
    assert (code != 0) is blocked, err
    (row,) = _log_rows(push_repo)
    assert row["result"] == verdict
    if verdict != "ok":
        assert f"refs/heads/main ({verdict})" in err


@pytest.mark.parametrize(
    ("wrapper", "selectors", "status", "older_pass", "expected"),
    [
        (["env"], ["a", "b"], "completed", False, "rejected"),
        (["./python"], ["a", "b"], "completed", False, "rejected"),
        (["env"], ["a"], "completed", False, "rejected"),
        (["env"], ["a", "b"], "failed", True, "indeterminate"),
        ([], ["a", "b"], "completed", False, "ok"),
        ([], ["a"], "completed", False, "rejected"),
        ([], ["a", "b"], "failed", True, "rejected"),
        (["env"], ["a", "b"], "completed", True, "ok"),
        (["env", "PYTEST_ADDOPTS=-k example"], ["a", "b"], "completed", True, "ok"),
    ],
)
def test_only_plain_check_can_cover_required_files_in_hook(
    push_repo, monkeypatch, capsys, wrapper, selectors, status, older_pass, expected
):
    from tests.test_verify_plan_coverage import A, B, _setup

    _git(push_repo, "remote", "remove", "origin")
    tip = _setup(push_repo)
    tree = _tree(push_repo)
    if older_pass:
        old = _receipt(push_repo, tree, argv=[*PREFIX, A, B], deselected=0)
        assert json.loads(old.read_bytes())["gating"]["eligible"]
    selected = [path for name, path in (("a", A), ("b", B)) if name in selectors]
    prefix = [*wrapper, *PREFIX] if wrapper != ["./python"] else ["./python", *PREFIX[1:]]
    path = _receipt(
        push_repo,
        tree,
        second=2,
        status=status,
        argv=[*prefix, *selected],
        passed=int(status == "completed"),
        deselected=0,
    )
    receipt = json.loads(path.read_bytes())
    if wrapper and status == "completed":
        assert receipt["gating"]["reason"] == "plan_files_missing"
    code, err = _evaluate_hook(push_repo, tip, "enforce", monkeypatch, capsys)
    assert (code == 0) is (expected == "ok"), err
    (row,) = _log_rows(push_repo)
    assert row["result"] == expected
    if not wrapper and status == "completed" and selectors == ["a"]:
        assert f"missed required test files {B}." in err


@pytest.mark.parametrize("name", CHECK_ENV_NAMES)
@pytest.mark.parametrize("coverage", [False, True])
def test_wrapped_environment_prefix_in_hook(push_repo, monkeypatch, capsys, name, coverage):
    from tests.test_verify_plan_coverage import A, B, _setup

    if coverage:
        _git(push_repo, "remote", "remove", "origin")
        tip = _setup(push_repo)
    else:
        tip = _policy(push_repo)
    selectors = [A, B] if coverage else [SELECTOR]
    argv = ["env", f"{name}=example", *PREFIX, *selectors]
    tree = _tree(push_repo)
    _receipt(push_repo, tree, argv=[*PREFIX, *selectors], deselected=0)
    path = _receipt(
        push_repo,
        tree,
        second=2,
        argv=argv,
        status="failed",
        passed=0,
        deselected=0,
    )
    receipt = json.loads(path.read_bytes())
    receipt["planned_commands"] = [shlex.join(argv)]
    path.write_text(json.dumps(receipt), encoding="utf-8")
    code, err = _evaluate_hook(push_repo, tip, "enforce", monkeypatch, capsys)
    assert code == 3, err
    assert f"with {name} set in front" in err
    (row,) = _log_rows(push_repo)
    assert row["result"] == "indeterminate"


@pytest.mark.parametrize(
    ("mode", "form", "status"),
    [
        ("warn", "wrapper", "completed"),
        ("warn", "leading", "failed"),
        ("enforce", "wrapper", "failed"),
        ("enforce", "leading", "completed"),
    ],
)
def test_environment_prefix_diagnostic_in_real_push(push_repo, monkeypatch, capsys, mode, form, status):
    _policy(push_repo)
    _bare_remote(push_repo)
    monkeypatch.setenv("PATH", _path_with_brigade())
    assert _gate(push_repo, "install", "--mode", mode) == 0
    capsys.readouterr()
    assignment = f"PY={SENTINEL_ENV_VALUE}"
    argv = ["env", assignment, *PREFIX, SELECTOR] if form == "wrapper" else [*PREFIX, SELECTOR]
    path = _receipt(push_repo, _tree(push_repo), argv=argv, status=status)
    receipt = json.loads(path.read_bytes())
    if form == "leading":
        receipt["commands"][0]["env"] = ["PY"]
    receipt["planned_commands"] = [shlex.join(argv) if form == "wrapper" else assignment + " " + shlex.join(argv)]
    path.write_text(json.dumps(receipt), encoding="utf-8")

    pushed = _push_with_verdict(push_repo)
    assert (pushed.returncode != 0) is (mode == "enforce"), pushed.stderr
    assert ENV_PREFIX_MESSAGE.replace("PATH", "PY") in pushed.stderr
    assert "brigade work verify run" in pushed.stderr and " --no-reuse" in pushed.stderr
    assert SENTINEL_ENV_VALUE not in pushed.stdout + pushed.stderr
    log = push_repo / ".git" / "brigade" / "push-gate.jsonl"
    assert SENTINEL_ENV_VALUE not in log.read_text(encoding="utf-8")
    (row,) = _log_rows(push_repo)
    assert row["result"] == ("rejected" if status == "completed" else "indeterminate")


@pytest.mark.parametrize(
    ("wrapper", "status", "older_pass", "mode", "expected"),
    [
        (["env"], "completed", False, "warn", "rejected"),
        (["env", "--"], "completed", False, "enforce", "rejected"),
        (["env", "-i"], "completed", True, "enforce", "ok"),
        (["env", "-u", "SETTING"], "failed", True, "enforce", "indeterminate"),
        (["timeout", "10"], "completed", False, "enforce", "rejected"),
        (["timeout", "10"], "failed", True, "warn", "indeterminate"),
        (["py.test"], "completed", False, "enforce", "rejected"),
        (["py.test"], "completed", True, "enforce", "ok"),
        (["py.test"], "failed", True, "enforce", "indeterminate"),
    ],
)
def test_wrapped_or_aliased_required_check_in_real_push(
    push_repo, monkeypatch, capsys, wrapper, status, older_pass, mode, expected
):
    argv = ["pytest", "-q", SELECTOR]
    _policy(push_repo, prefix=argv[:2])
    _bare_remote(push_repo)
    monkeypatch.setenv("PATH", _path_with_brigade())
    assert _gate(push_repo, "install", "--mode", mode) == 0
    capsys.readouterr()
    tree = _tree(push_repo)
    if older_pass:
        _receipt(push_repo, tree, argv=argv)
    alias = wrapper == ["py.test"]
    recorded = [*wrapper, *(argv[1:] if alias else argv)]
    path = _receipt(push_repo, tree, second=2, status=status, argv=recorded)
    receipt = json.loads(path.read_bytes())
    receipt["planned_commands"] = [shlex.join(recorded)]
    path.write_text(json.dumps(receipt), encoding="utf-8")
    pushed = _push_with_verdict(push_repo)
    assert (pushed.returncode != 0) is (mode == "enforce" and expected != "ok"), pushed.stderr
    assert _log_rows(push_repo)[0]["result"] == expected
    if expected != "ok":
        form = "under the spelling" if alias else "through"
        assert (
            f"A run of the required check {form} {wrapper[0]} does not count. Run the required check again as declared."
        ) in pushed.stderr
        remedy = (
            f"brigade work verify run --target {push_gate_display.shell_arg(str(push_repo))} "
            f"--argv-json {push_gate_display.shell_arg(json.dumps([*argv[:2], 'tests/test_example.py']))} --no-reuse"
        )
        assert remedy in pushed.stderr


@pytest.mark.parametrize(("program", "alternate"), SAME_NAME_SPELLINGS)
@pytest.mark.parametrize("wrapper", SPELLING_WRAPPERS)
@pytest.mark.parametrize("status", ["completed", "failed"])
def test_same_name_spelling_in_real_push(push_repo, monkeypatch, capsys, program, alternate, wrapper, status):
    _policy(push_repo, prefix=[program, "-q"])
    _bare_remote(push_repo)
    monkeypatch.setenv("PATH", _path_with_brigade())
    assert _gate(push_repo, "install", "--mode", "enforce") == 0
    capsys.readouterr()
    tree = _tree(push_repo)
    # The in-process matrix exercises both older-pass cases for every spelling.
    older_pass = status == "failed" or wrapper == ("env",) or alternate.startswith(".")
    if older_pass:
        _receipt(push_repo, tree, argv=[program, "-q", SELECTOR])
    argv = [*wrapper, alternate, "-q", SELECTOR]
    path = _receipt(push_repo, tree, second=2, argv=argv, status=status)
    receipt = json.loads(path.read_bytes())
    receipt["planned_commands"] = [shlex.join(argv)]
    path.write_text(json.dumps(receipt), encoding="utf-8")

    push = _push_with_verdict(push_repo)
    (row,) = _log_rows(push_repo)
    expected = "indeterminate" if status == "failed" else "ok" if older_pass else "rejected"
    assert row["result"] == expected, push.stderr
    assert (push.returncode == 0) is (expected == "ok"), push.stderr
