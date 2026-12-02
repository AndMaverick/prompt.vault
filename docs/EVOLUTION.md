# Evolution of prompt.vault

## 1. History

Baseline, from `git log`:

- 73300e1 2026-11-08 first module; 8ec43a7 2026-11-08 first tests; bbfcf9d README; 44c2f51 CI workflow.
- 4d724dc 2026-11-19 0.2.0: tamper-evident log, promotion stages, fail-closed gates, strict templates, linter, blame, CLI.
- 2cf2eef, fd02c33, b6dcdc8, 5c013f9 (2026-11-19 to 2026-11-20): README edits and merges.

New work, 2026-12-02 (local commits):

- 5ed119c durable SQLite store and prompt composition with the dependency graph.
- f465a31 closure gate, CLI commands, `.db` support in the CLI, benchmark.
- 11e821c type and lint clean, worked example.
- f2af63d versioned schema and migration, JSONL import, fresh reads.
- c26bfa9 tenant isolation and roles.
- bb9a0f5 CLI import.
- 46ede84 grants in the chain, semantic diff, drift gate, rollback impact check.
- 09b3151 carries README, STATUS.md, CHANGELOG.md and this file, and the CI change to pytest.

## 2. Defects and corrections

No defects were found in the baseline code during this work. The existing 78 tests pass unchanged.

## 3. Architectural decisions and tradeoffs

- The log stays the source of truth. `DurableVault` subclasses `PromptVault` and stores the same events, one per row, so the chain, `verify` and every read method are the original code and a `.db` produces byte-identical JSONL to the in-memory vault (tested).
- Writes are `BEGIN IMMEDIATE` plus replay of events appended by others, then the operation, then commit. This is pessimistic locking for the write itself and optimistic checking (`expected=`) for the caller's view. Cost: a gate runs under the write lock.
- After any failure the in-memory state is discarded and rebuilt from the database, so memory never holds an event that is not durable.
- Includes use a separate syntax (`{{> name@v2}}`) so the existing placeholder grammar and rendering are untouched. Compilation is expansion plus a pinned closure; the closure hash is what a release records.
- The cycle finder is iterative, so a long chain cannot hit the recursion limit; expansion depth is capped at 32.

## 4. Distinctive subsystems

- `prompt_vault/durable.py`: `DurableVault._write`, `_sync`, `_record`, `commit(expected=)`, `tamper_check`. Tests: `tests/test_durable.py` (threads, fault injection, SIGKILL, tampering, equivalence with the in-memory vault).
- `prompt_vault/compose.py`: `compile`, `closure_hash`, `verify_closure`, `find_cycles`, `impact`, `commit_checked`, `closure_gate`. Tests: `tests/test_compose.py`.
- `prompt_vault/tenancy.py`: `TenantView`, `AccessPolicy`, `_Scoped`. Tests: `tests/test_tenancy.py` (roles, revocation, hostile names, cross-tenant includes, forged author, concurrency).
- `prompt_vault/durable.py`: `_migrate`, `SCHEMA_VERSION`, `import_jsonl`, fresh reads. Tests: `tests/test_migrate_import.py` (upgrade from the 09b3151 schema built with `git archive`, import and tamper rejection, cross-connection reads).
- `prompt_vault/semdiff.py`: `semantic_diff`, `nodes`. `prompt_vault/lifecycle.py`: `drift_gate`, `rollback_impact`, `safe_rollback`. Grants: `PromptVault.grant`, `AccessPolicy(vault)`. Tests: `tests/test_lifecycle.py`.
- CLI: `import`, `graph`, `impact`, `compile`, and `.db` files, tested in `tests/test_cli.py::test_cli_durable_db_and_compose`.
- Worked example: `examples/composed_release.py`. Benchmark: `bench.py`.

- Schema versioning uses `PRAGMA user_version`; the v1 to v2 step adds nullable columns and backfills them in one transaction, and the backfill runs on every open so rows from an older writer are repaired. The hash chain is never rewritten by a migration.
- Tenancy is a view over a shared vault, with names prefixed `tenant/`. The bare-name grammar excludes the separator, so a name cannot address another tenant; includes are checked with the same grammar. The principal is the author of record. Chosen over one file per tenant for a single chain and simple queries; the cost is that isolation is at the API, not the file.
- Reads refresh on every call: simple and always correct, at the cost of a query per read.
- Gates stay under the write lock because the check and the move must be one atomic step; this serialises slow gates.

- Grants are ordinary events in the same chain (`grant` events, replayed into `PromptVault.grants`), so there is one log to publish and verify. `note()` records informational events (rollback checks) the same way and changes no state.
- The semantic diff works on parsed nodes (words, variables, includes), and its score averages both directions so it is symmetric. It is lexical on purpose: cheap, deterministic and explainable, with the limits stated in `semdiff.py`.
- The drift gate returns its evidence through the existing gate result, so the decision lands in the deploy event with no new mechanism. Rollback impact compiles each dependant before and after against an overlay of the vault, without writing anything.

## 5. Unresolved challenges kept on purpose

See the known limitations in `STATUS.md`: gates under the write lock, tenancy isolating the API but not the file, grants in memory unless a vault-backed policy is used, global stages, a non-atomic check-then-rollback, a lexical similarity score, no prompt config schema migration, no power-loss test.

## 6. Reproduction

```
python -m pytest -q                       # 130 passed in 1.84 s
python -m coverage run --branch -m pytest -q && python -m coverage report
python bench.py                           # figures in STATUS.md
PYTHONPATH=. python examples/composed_release.py
```

## 7. Possible evaluation and training uses

- A concurrent prompt registry that gives agent and evaluation harnesses a verifiable record of exactly which prompt versions, and which dependency closure, produced a run.
- Closure hashes as reproducibility keys for evaluation results.
- Impact analysis to choose which evaluations to re-run when a shared fragment changes.
