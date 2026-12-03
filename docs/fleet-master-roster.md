# Fleet master roster

This document defines the first safe contract for issue #1259. It is separate
from the `/preference` routing pins and the versioned `/models` admission roster.
Those existing surfaces remain unchanged.

## Version 1 document

The JSON document contains `schema`, a positive integer `revision` no greater
than `9007199254740991`, and a list of `seats`. Each seat has a unique `name`,
one executable `cli` name, a `model`, a `purpose` label and `caveats` labels, a
list of named `fallbacks`, and an `enabled` flag. The parser rejects unknown
properties so future versions must add fields deliberately.

```json
{
  "schema": "brigade.fleet_master_roster.v1",
  "revision": 1,
  "seats": [
    {
      "name": "implementer",
      "cli": "codex",
      "model": "gpt-6.1-sol",
      "purpose": "implementation",
      "caveats": ["focused-verification"],
      "fallbacks": [],
      "enabled": true
    }
  ]
}
```

The contract caps documents at 256 KiB, seats at 128, and every string value
at 160 characters. Descriptive fields use exact, case-sensitive labels. There
is no free-text field or pattern-based leak detector. Old prose values must be
replaced with these labels before validation.

| Field | Allowed values |
| --- | --- |
| `purpose` | `implementation`, `review`, `research`, `planning`, `triage`, `documentation`, `security-review` |
| `caveats` | `focused-verification`, `authentication-required`, `read-only`, `manual-approval` |

`purpose` is required and describes the seat's primary role. `caveats` defaults
to an empty list, accepts at most 16 entries, and rejects duplicate or unknown
values. Caveat order is preserved in the canonical document. The labels
express declarations. Validation does not enforce a verification gate,
authentication, read-only execution, or approval.

Identifiers use ASCII grammars, matched against the entire value:

- Seat names, fallback names, and executable names match
  `[a-z][a-z0-9._-]{0,63}`. `cli` is one bare executable name. Arguments stay local.
- Model IDs contain one to four slash-separated components. Each component
  matches `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. One optional context suffix,
  matching `\[[0-9]{1,4}[km]?\]`, may follow the final component. Examples are
  `openai/gpt-6.1-sol` and `claude-opus-5-5[1m]`. The complete ID must fit
  within 160 characters. Colons, leading dots, empty components, whitespace,
  URLs, assignments, environment syntax, and command quoting are excluded.

Identifiers are published as written and are not screened for secrets. Use
public seat, executable, and model identifiers. Keep credentials, local profile
names, and filesystem locations in the local execution roster. A slash in a
model ID denotes a provider namespace. The grammar cannot distinguish that ID
from a similarly spelled relative path.

The parser also rejects unknown fields, duplicate JSON keys or seat names,
invalid revisions, and invalid fallback references. Revision values must be
integers, with booleans and floats rejected. Fallbacks cannot repeat, refer to
their own seat, or target a seat that defines its own fallbacks. Invalid text
is rejected without including its value in an error message.

Validate a candidate file locally before sharing it:

```bash
brigade fleet roster validate --file master-roster.json --json
```

The command reports the revision, seat count, and canonical digest. The digest
is SHA-256 over compact JSON with sorted object keys, encoded as UTF-8 without
ASCII escaping. It does not publish the document or change the local execution
roster.

## Preview missing seats

```bash
brigade fleet roster preview --file master-roster.json --target .
```

Preview validates the master file and resolves the local roster in the usual
order: workspace, linked worktree's parent checkout, then the user roster.
`--target` defaults to the current directory. A missing or invalid local
roster stops the preview.

Each exact local name takes precedence for the entire seat, even if that seat
is disabled or cannot run on this machine. The preview lists only enabled
master seats whose names are absent locally. A candidate needs local execution
setup if Brigade has no adapter for its CLI, local policy disallows the
adapter, or its executable is unavailable. The preview checks executable
availability without launching a CLI or checking sign-in.

Use `--json` to get a `fills` list of seat names and
`needs_local_setup` booleans. Both output formats omit local paths, commands,
environment values, and authentication references. The preview runs offline
and writes no roster or other state.

## Publish and fetch

An administrator can publish a validated file to the configured Fleet Hub.

```bash
brigade fleet roster publish --file master-roster.json --expect-revision 0 --json
```

Use expected revision zero before the first publication. Each update declares
the current Hub revision in `--expect-revision` and carries a higher
revision in the file. An exact replay returns the original publication
metadata, including its UTC timestamp. A competing write or a changed
document at a committed revision returns HTTP 409. Publication metadata
includes the revision, canonical SHA-256, time, and authenticated principal
label `admin`.

A machine with a current node enrollment can fetch the published roster.

```bash
brigade fleet roster fetch --json
```

The result reports `source` as `hub`, `cache`, or `local`, plus the
cache age in seconds when available. A `local` result leaves the machine's
local roster available and exits with status 1 to indicate that no master
document was obtained. Fetch reads the node credential and the local node ID
from the existing fleet enrollment configuration.

The Hub exposes a bearer-authenticated `POST /master-roster` for the admin.
Its JSON body contains integer `expected_revision` and `document`, a string
containing the v1 JSON document. This preserves validation of duplicate
document keys. An enrolled node reads `GET /master-roster` with its bearer
and its ID in the `X-Brigade-Node-Id` header. The response includes the
publication metadata, the authenticated `node_id`, and the `document` as a
JSON object. The Rust Hub front end forwards both methods to the Python
handler.

The client keeps a private cache under the Brigade fleet configuration
directory. It binds each record to the configured Hub URL, node ID, and
enrollment credential using a keyed integrity check. The cache stores no
bearer token. Fetch locks the cache and makes its previous record ineligible
before contacting the Hub. If this step fails, fetch reports `local`.
During a timeout, transient connection failure, or HTTP 502, 503, or 504,
fetch can restore the previous record for up to 15 minutes from its original
successful fetch. Authorization refusal leaves the cache empty. The roster
client refuses HTTP redirects. The client checks the document,
digest, publisher metadata, and node ID before refreshing the cache. Updates
refuse a revision below the cached revision or different content at the same
revision.

Publication and fetch are explicit operations. Preview remains available
offline, and each machine owns its local execution and sign-in configuration.
