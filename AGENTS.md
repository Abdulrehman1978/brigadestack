# AGENTS.md

Brigade is a zero-runtime-dependency Python CLI for agent memory, handoffs, and
local guardrails, published to PyPI as `brigadestack` (with `brigade-cli` as the
compatibility alias). Source lives in `src/brigade/`, tests in `tests/`, and
harness/depth/include manifests in `src/brigade/templates/`.

Installing, evaluating, or adapting Brigade for a user's workspace? Follow
[docs/agents-guide.md](docs/agents-guide.md) instead. This file is for
developing Brigade itself; contributor policy lives in `CONTRIBUTING.md`.

## Definition of Done

Run `brigade work verify required --worktree --json` to preview the plan. For a
selective plan of up to 20 files, run the entire `run_argv` array together in
one verify run; for a broader plan, run one relevant focused check and rely on
required CI for the full suite:

```bash
brigade work verify required --worktree --json
brigade work verify run --target . --argv-json '["./scripts/verify-focused","--","tests/test_verify_gate.py","tests/test_verify_required.py"]' --capture brigade-work
```

`./scripts/verify-focused` runs ruff lint, ruff format check, version-sync,
managed snapshot, template-profile snapshot, mypy, and the named pytest
selectors. Report the actual result, paste any failure verbatim, and never claim
success you did not observe.

Required `ci-gate` on the exact head commit supplies full suite and coverage
evidence. Wait for `ci-gate` on the head SHA after pushing. Do not run
`./scripts/verify` in normal work, before a PR or merge, inside a review lane,
or on `main` to compare failures; run it only when the operator asks to
[reproduce CI locally](CONTRIBUTING.md#reproducing-ci-locally) (exit 75 means
another full gate holds the slot; do not retry).

CI-only jobs cover slower or platform-oriented checks: `content-guard`,
`repo-metadata`, `changelog-fragments`, `install-from-source`,
`quickstart-smoke`, and `windows-native-acceptance`.

Setup, if `.venv/` is missing:

```bash
python -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
```

## Rules

- **Protected CI changes:** The author never approves the change or applies
  `workflow-change-approved`. The PR conductor applies the label only after an
  independent security review of the protected-path diff at the current head
  says to ship (comment naming commit and protected files). A new head needs the
  label again, and a new review if protected files changed. See
  [docs/workflow-guard.md](docs/workflow-guard.md).
- **Failing tests:** Fix the code; never weaken, skip, or delete a test to get
  green. If a test itself is wrong, state why and get agreement first.
- **Pushing & hooks:** Assigned in-house work may push a feature branch and open
  a PR without re-asking. Never push to `main`. Never bypass the content-guard
  pre-push hook with `--no-verify`; fix the flagged leak or add a reviewed
  inline allow-tag (`<!-- content-guard: allow <rule-id> -->`).
- **Build/test/release commands:** Never invent commands; verify in
  `pyproject.toml`, `.github/workflows/ci.yml`, and `CONTRIBUTING.md`, or report
  what is missing.
- **Temp-target isolation:** Never run `ingest`, `init`, `operator`, or
  `quickstart` against the real operator workspace or home directory during
  development. Use `tmp_target` (`tests/conftest.py`) or `$(mktemp -d)`.
- **No private data:** Never put personal details, hostnames, IPs, account IDs,
  or live auth profiles in templates, fixtures, or tests (`content-guard` CI
  fails on them).
- **Scope gates:** Adding a runtime dependency, or a new top-level harness,
  depth, or include, needs an issue/discussion per `CONTRIBUTING.md` first.
- **Changelog fragments:** For user-visible changes, never edit `CHANGELOG.md`
  outside a release commit. Add `changelog.d/<pr-or-slug>.md` with `- ` bullets
  and run `python3 scripts/changelog_fragments.py check`.
- **Version bumps:** Update `pyproject.toml`, `src/brigade/__init__.py`, and
  every template `_brigade_version` together, then run
  `python scripts/version_sync.py --check`.
- **Commits & GitHub attribution:** Use conventional commits with agent
  `Co-Authored-By` trailers on in-house `escoffier-labs` / `solomonneas` repos
  (trailer-free on external upstream PRs). Follow `CONTRIBUTING.md` ("Agent
  attribution") on issues, PRs, and review comments.

## Orientation

- Entry point: `brigade.cli:process_main` (`brigade.cli:main` is the library
  API). Command families live in `src/brigade/cli/` (one module per group, wired
  through `src/brigade/cli/__init__.py`).
- Adding a harness adapter: follow `CONTRIBUTING.md` (manifest, templates,
  `KNOWN_HARNESSES`, CI matrix, `docs/overview.md`, `docs/technical-guide.md`).
- Doctor checks return `OK`, `INFO`, `WARN`, `FAIL`, or `MANUAL` (`WARN`/`MANUAL`
  for optional wiring; `FAIL` for broken profiles).
- Local smoke check (same shape as CI `install-from-source`):
  `target="$(mktemp -d)" && git init -q -b main "$target" && python -m brigade init --target "$target" --depth workspace --harnesses claude,codex --no-care && python -m brigade doctor --target "$target"` (`0 failed` is the success signal).
- `docs/plans/` and `docs/specs/` are gitignored scratch space. For Beads
  planning scratch integration (`bd 1.3.x`), see
  [docs/beads-with-brigade.md](docs/beads-with-brigade.md).

## Memory Handoff

Write a handoff only when the session produced durable knowledge absent from the
repo, git history, or existing cards (check `brigade memory search` first). Write
it with `brigade handoff draft` (atomic write; see `docs/handoff-promotion.md`
and the [packaged handoff template](src/brigade/templates/claude/memory-handoffs/TEMPLATE.md)). Otherwise end
with `Nothing durable: <reason>` and write no file.
