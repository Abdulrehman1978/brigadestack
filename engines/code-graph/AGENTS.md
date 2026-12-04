# AGENTS.md

Brigade Code Graph: a tree-sitter indexer with a CLI (`brigade-code-graph`) and
a stdio MCP server (`brigade-code-graph-mcp`). See [README.md](README.md) for
design. CI runs `cargo fmt --check`, `cargo clippy --all-targets --all-features
-- -D warnings` and `cargo test --all-features`; tests pin the MCP tool list,
read-only query connections, the network-free default build, and extractor
output against each `EXTRACTOR_FINGERPRINT`.

Judgment calls no test covers:

- Schema, JSON output shapes and MCP tool contracts are stable. Discuss a
  breaking change before making it.
- The only sanctioned graph write from MCP is `refresh: true` on a supported
  query. Keep its 10-second wait and fail-open `refresh_error` note.
- A change to the shared symbol-id derivation in `src/extractors/common.rs`
  ships as a schema migration that rewrites ids in place (see the v7 rewrite
  in `src/store/schema.rs`), not as a fingerprint bump on every language.
