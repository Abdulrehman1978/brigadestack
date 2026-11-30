# Shared memory tested

These Linux trials used two separately started Codex CLI sessions per host.
Both sessions used the same disposable Brigade workspace. The writer
drafted a handoff, the operator reviewed and filed it, and the reader used
`brigade memory search` to retrieve the card. The reader's prompt included
the topic only.

Use the [scratch workspace and filing steps](brigade-in-rex.md#pass-a-handoff-between-two-codex-sessions)
from the Rex guide. Run each launch command twice with separate writer and
reader sessions. Launch the reader after ingest reports one promotion and
zero failures. Each result below verifies Brigade memory retrieval through
the named launch interface.

## Herdr terminal CLI

Tested with the [Herdr terminal workspace manager](https://github.com/herdrdev/herdr)
0.9.5, Codex CLI 0.169.0 with ChatGPT login and Standard service, and
Brigade 0.33.0 on Linux x86-64.

Start a named Herdr server in its own terminal:

```bash
herdr --session brigade-memory server
```

For each run, set `role` to `writer` or `reader` and set `prompt` to that
session's prompt. Create a workspace for that role and set `pane` to the
returned `result.root_pane.pane_id`.

```bash
herdr --session brigade-memory workspace create --cwd "$scratch" --label "$role" --no-focus
herdr --session brigade-memory agent start "$role" --kind codex --pane "$pane" -- \
  -m gpt-6.2-sol -c 'service_tier="default"' -c 'model_reasoning_effort="low"' "$prompt"
```

The reader searched for `Shared memory checkpoint` and returned the exact
summary, “The copper lantern maps thirteen winter islands,” from
`memory/cards/shared-memory-checkpoint.md`. The search also returned
other hits, so the check matched the target card and its summary.

## Agent Deck CLI

Tested with [Agent Deck](https://github.com/asheshgoplani/agent-deck) 1.16.42,
tmux 3.4, Codex CLI 0.169.0 with ChatGPT login and Standard service, and
Brigade 0.33.0 on Linux x86-64.

Set `role` to `writer` or `reader` and `prompt_file` to the file containing
that session's prompt. The two launches use distinct Agent Deck sessions on
the same named tmux socket. Configure Codex for Standard service before
launching.

```bash
agent-deck launch "$scratch" -c codex --model gpt-6.2-sol --effort low \
  --title "$role" --no-parent --no-identity --tmux-socket brigade-memory \
  --message-file "$prompt_file" --json
```

The reader searched for `Juniper astrolabe checkpoint` and returned the
exact summary, “A silver thimble measures nineteen blue tides,” from
`memory/cards/shared-memory-checkpoint.md`.
