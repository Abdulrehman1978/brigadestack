# CLAUDE.md - Claude Code Rules

@AGENTS.md

## Project rules

- Follow `AGENTS.md` in this repo. This file is the Claude Code bridge; cross-harness rules live in `AGENTS.md`.

## Memory handoff

The canonical memory owner on this repo is **{{memory_owner_name}}**. Keep local session context in Claude Code, and write durable knowledge (absent from the repo, git history, or existing cards) to `.claude/memory-handoffs/` with `brigade handoff draft` after checking `brigade memory search`. Otherwise end with `Nothing durable: <reason>` and write no file.

## Brigade work loop

- Start with `brigade work brief` (invoke `brigade-work`).
- Check `brigade work mode show` for the workspace. In Strict, use `brigade work verify run --target . --command "<test>" --capture auto`. In Off and Observe, run checks directly or use the same command for an optional receipt.
- For large scoping work, invoke `ultra-work-scout` first.

## Closeout & Git

- Report the exact verification command and observed result (or concrete blocker), plus where any Memory Handoff landed.
- Use conventional commits. Do not add `Co-Authored-By` or AI-attribution trailers unless local repo policy authorizes them.
- Never bypass pre-push hooks (`--no-verify`) or push directly to `main` on shared repos.
