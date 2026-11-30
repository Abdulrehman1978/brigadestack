# Running Brigade with Rex on Linux

[Rex](https://www.superlogical.com/rex/docs/) runs interactive agents in
terminal blocks. Use Brigade in the workspace those agents share to pass
handoffs from one session to the next.

## Use a personal Rex server

Start with Rex, Codex CLI, and Brigade installed on the Linux server. Run
the personal server under the OS account that owns your Codex login and
Brigade configuration. In a Rex terminal, run these checks:

```bash
id -un
test -t 0 && test -n "$REX_SESSION" && test -n "$REX_BLOCK"
rex version
codex --version
codex login status
brigade --version
```

Check that the terminal runs under your own OS account and that Codex reports
the login you expect. Check `REX_SESSION` and `REX_BLOCK` for Rex context.
The terminal type can depend on whether Rex terminfo is installed.

On Linux, the system-wide `rex.service` runs commands as the shared `rex`
account, whose home is `/var/lib/rex`. Your personal login, hooks, and
home-relative Brigade configuration won't be loaded there. Use a personal
server or ask your administrator about Rex's per-account login server. For
remote access, follow Rex's SSH instructions. Plain HTTP with anonymous
access gives each connection full access to the server.
[Shared server](https://www.superlogical.com/rex/docs/linux/shared-server),
[login server](https://www.superlogical.com/rex/docs/linux/login-server),
[remote access](https://www.superlogical.com/rex/docs/linux/remote-access).

## Pass a handoff between two Codex sessions

Make a scratch workspace on the server. Use the same workspace path from
both Rex terminals.

```bash
scratch="$(mktemp -d)"
git init -q -b main "$scratch"
brigade init --target "$scratch" --depth workspace --harnesses codex --no-care --no-wire
env -u BRIGADE_RECEIPT_SIGNING_KEY_FILE brigade receipts keygen --target "$scratch"
cd "$scratch"
```

1. Start a new interactive `codex` session inside Rex. Give it a distinctive
   phrase and ask it to run this command with that phrase substituted for
   the example. Record the draft path the command prints, then exit Codex.

   ```bash
   phrase='A compass points to the paper moon'
   brigade handoff draft --target . --inbox codex --type setup \
     --title 'Rex checkpoint' --id rex-checkpoint --action create-card \
     --target-card rex-checkpoint.md --summary "$phrase" --fact "$phrase" \
     --content "$(cat <<EOF
   ---
   title: Rex checkpoint
   category: setup
   tags: [rex, smoke-test]
   summary: $phrase
   ---

   $phrase
   EOF
   )"
   ```

2. In the scratch workspace, review the draft's content. Replace
   `<draft-path>` below with the path reported by the writer. Apply only
   after the dry run shows one promotion and zero inboxed or failed drafts.

   ```bash
   brigade handoff lint --target . '<draft-path>'
   brigade ingest --target . --dry-run --promote-cards --no-tend
   brigade ingest --target . --promote-cards --no-tend
   ```

   Confirm the apply reports one promotion and zero inboxed or failed drafts
   before starting the reader.

3. Open another Rex terminal in the same scratch workspace and start a
   fresh interactive `codex` session. Ask it to run the following command
   and quote the checkpoint phrase it finds. Keep the phrase out of this
   session's prompt.

   ```bash
   brigade memory search --target . --json 'Rex checkpoint'
   ```

`brigade handoff list` and `brigade handoff show` report draft metadata.
The filed card supplies the content for `brigade memory search`. If ingest
reports `origin-review-required`, follow the
[handoff review process](handoff-promotion.md#origin-gate-for-automatic-filing).

## Read the two results separately

On Linux x86-64, this test used Rex `0.0.1794283804-gc3af96`, Codex CLI
`0.169.0` with ChatGPT login and Standard service, and Brigade `0.33.0`.
The writer created a draft, Brigade filed one card, and the independently
started reader quoted the exact checkpoint from the search result. The test
used a personal server over a Unix socket and required no hook installation.

Rex's `rex block call -b <block-id> program_status` reported Codex activity
such as `working` and `done`. Codex emits that status natively through OSC
7501. Brigade's draft and card are workspace records that carry the
checkpoint across sessions. A T3 Code thread or a headless `brigade run`
seat runs outside the Rex terminal flow described here. The
[Rex status spike](https://github.com/escoffier-labs/brigadestack/issues/2474#issuecomment-6769220906)
covers native status behavior in more detail.
