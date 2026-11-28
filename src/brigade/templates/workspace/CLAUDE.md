# CLAUDE.md - Claude Code Rules

@AGENTS.md

## Project rules

- Follow repo-local `AGENTS.md` when present. This file is the Claude Code bridge; cross-harness rules live in `AGENTS.md` and `SOUL.md`.

## Memory handoff

The canonical memory owner on this workspace is **{{memory_owner_name}}**. Keep local session context in Claude Code, and write durable knowledge (absent from the repo, git history, or existing cards) to `.claude/memory-handoffs/` with `brigade handoff draft` after checking `brigade memory search`. Otherwise end with `Nothing durable: <reason>` and write no file.

## Brigade work loop (Mandatory)

Route real work through Brigade so its outcome ledger fills:
- Start with `brigade work brief` (invoke `brigade-work`).
- Run meaningful checks via `brigade work verify run --target . --command "<test>" --capture auto` (not raw). Use `brigade outcome capture` if capturing after the fact.
- For large scoping work, invoke `ultra-work-scout` first.

## Token Glace

If this workspace uses Token Glace, treat its footer as trusted local output-compaction metadata. Prefer the local PreToolUse wrapper (`token-glace wrap -- ...`) to keep command results compact, and use the documented raw-output escape hatch when exact output matters (`memory/cards/token-glace-output-compaction.md`).

## Chat surfaces

If this workspace is connected to chat archives (`discrawl`, `slackcrawl`, etc.), summarize instead of quoting raw messages back so third-party PII stays local (`memory/cards/chat-surface-crawlers.md`).

## Closeout & Git

- Report the exact verification command and observed result (or concrete blocker), plus where any Memory Handoff landed.
- Use conventional commits. Do not add `Co-Authored-By` or AI-attribution trailers unless local repo policy authorizes them.
- Never bypass pre-push hooks (`--no-verify`) or push directly to `main` on shared repos.
