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
- A later commit carries README, STATUS.md, CHANGELOG.md and this file, and the CI change to pytest.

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
- CLI: `graph`, `impact`, `compile`, and `.db` files, tested in `tests/test_cli.py::test_cli_durable_db_and_compose`.
- Worked example: `examples/composed_release.py`. Benchmark: `bench.py`.

## 5. Unresolved challenges kept on purpose

See the known limitations in `STATUS.md`: stale reads until `refresh()`, gates under the write lock, no JSONL to SQLite import, no tenant isolation, no config schema migration, no power-loss test.

## 6. Reproduction

```
python -m pytest -q                       # 98 passed in 1.40 s
python -m coverage run --branch -m pytest -q && python -m coverage report
python bench.py                           # figures in STATUS.md
PYTHONPATH=. python examples/composed_release.py
```

## 7. Possible evaluation and training uses

- A concurrent prompt registry that gives agent and evaluation harnesses a verifiable record of exactly which prompt versions, and which dependency closure, produced a run.
- Closure hashes as reproducibility keys for evaluation results.
- Impact analysis to choose which evaluations to re-run when a shared fragment changes.
