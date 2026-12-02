# Changelog

## Unreleased

- 5ed119c: `prompt_vault.durable.DurableVault`, the hash-chained log in SQLite (WAL, synchronous FULL) with transactional writes, replay of other writers' events, `expected=` optimistic concurrency and `ConflictError`. `prompt_vault.compose`: `{{> name}}` includes, compile with pinned closure and closure hash, dependency graph, cycle detection, impact analysis.
- f465a31: `closure_gate` release gate, CLI commands `graph`, `impact`, `compile`, `.db` and `.sqlite` vault files in the CLI, `bench.py`.
- 11e821c: type and lint clean, worked example `examples/composed_release.py`.
- f2af63d: versioned SQLite schema (`user_version`, v2 adds `kind` and `at`) with a tested upgrade from the v1 database of 09b3151, `DurableVault.import_jsonl` preserving the chain, reads refresh from the database.
- c26bfa9: `prompt_vault.tenancy`: `AccessPolicy`, `TenantView`, roles, per-tenant namespaces, cross-tenant include refusal.
- bb9a0f5: CLI `import`.
- 46ede84: access grants recorded in the chain (`PromptVault.grant`, `AccessPolicy(vault)`), `prompt_vault.semdiff` (structural and semantic diff), `prompt_vault.lifecycle` (`drift_gate`, `safe_rollback`, `rollback_impact`), `PromptVault.note`.
- Documentation: README section, STATUS.md, docs/EVOLUTION.md. CI now runs the suite with pytest.

## 0.2.0

See the history in docs/EVOLUTION.md (commit 4d724dc).
