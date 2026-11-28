# Fleet CI and local focused gates

The Hub CI board keeps GitHub required checks and node-local verification in
separate fields. GitHub remains authoritative for required checks and merge
readiness. A local receipt never changes a GitHub check result.

The publisher requires a valid workspace signature on the verification
receipt. If the workspace has no receipt signing key, create one once with
`brigade receipts keygen --target .`.

After `brigade work verify run --target . --command "<focused command>"`
completes in a clean checkout, publish that exact receipt with:

```sh
brigade fleet ci gate publish --target . --run-id <verify-run-id>
```

The publisher accepts only a receipt whose tree and recorded HEAD match the
clean current checkout and whose recorded repository identity is its GitHub
origin. It posts the repository, exact head SHA, result, scoreability, and
SHA-256 digests of the receipt and planned command list using the enrolled
node token. It sends no command text, logs, or receipt body. Publication is
an explicit CLI action after verification. It does not run from a Git push
hook and starts no scheduler or daemon.

On `/deck/ci`, the local focused-gate result appears in its own column beside
the GitHub facts. The entry names its SHA and is marked stale when that SHA is
not the fresh observed default-branch head. A stale receipt is never current
coverage. Receipts produced with `--command` remain non-scoreable under the
existing verification eligibility rules.
