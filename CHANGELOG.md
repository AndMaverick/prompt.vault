# Changelog

## Unreleased

- 5ed119c: `prompt_vault.durable.DurableVault`, the hash-chained log in SQLite (WAL, synchronous FULL) with transactional writes, replay of other writers' events, `expected=` optimistic concurrency and `ConflictError`. `prompt_vault.compose`: `{{> name}}` includes, compile with pinned closure and closure hash, dependency graph, cycle detection, impact analysis.
- f465a31: `closure_gate` release gate, CLI commands `graph`, `impact`, `compile`, `.db` and `.sqlite` vault files in the CLI, `bench.py`.
- 11e821c: type and lint clean, worked example `examples/composed_release.py`.
- Documentation: README section, STATUS.md, docs/EVOLUTION.md. CI now runs the suite with pytest.

## 0.2.0

See the history in docs/EVOLUTION.md (commit 4d724dc).
