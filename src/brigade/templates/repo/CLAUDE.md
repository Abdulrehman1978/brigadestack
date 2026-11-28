# CLAUDE.md - Claude Code Rules

@AGENTS.md

## Project rules

- Follow `AGENTS.md` in this repo. This file is the Claude Code bridge; cross-harness rules live in `AGENTS.md`.

## Memory handoff

The canonical memory owner on this repo is **{{memory_owner_name}}**. Keep local session context in Claude Code, and write durable knowledge (absent from the repo, git history, or existing cards) to `.claude/memory-handoffs/` with `brigade handoff draft` after checking `brigade memory search`. Otherwise end with `Nothing durable: <reason>` and write no file.

## Brigade work loop (Mandatory)

Route real work through Brigade so its outcome ledger fills:
- Start with `brigade work brief` (invoke `brigade-work`).
- Run meaningful checks via `brigade work verify run --target . --command "<test>" --capture auto` (not raw). Use `brigade outcome capture` if capturing after the fact.
- For large scoping work, invoke `ultra-work-scout` first.

## Closeout & Git

- Report the exact verification command and observed result (or concrete blocker), plus where any Memory Handoff landed.
- Use conventional commits. Do not add `Co-Authored-By` or AI-attribution trailers unless local repo policy authorizes them.
- Never bypass pre-push hooks (`--no-verify`) or push directly to `main` on shared repos.
