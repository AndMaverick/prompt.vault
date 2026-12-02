# Status

Measured on 2026-12-02, Python 3.13, shared container (2 CPUs, other jobs running), ext4 disk.

## Size

- Product source (`git ls-files 'prompt_vault/*.py'`): 1738 physical lines, 1444 non-blank. New in this round: `durable.py`, `compose.py`, `tenancy.py`, `semdiff.py`, `lifecycle.py`, plus edits to `cli.py` and `__init__.py`.
- Tests (`git ls-files 'tests/*.py'`): 1390 physical lines, 1157 non-blank. New: `test_durable.py`, `test_compose.py`, `test_migrate_import.py`, `test_tenancy.py`, `test_lifecycle.py`, two CLI tests.

## Tests

- `python -m pytest -q`: 130 passed, 0 failed, 1.84 s. 78 of those are the original tests, unchanged. Load average at the start of the run: 1.51.
- Coverage (`coverage run --branch`): 96% total, `durable.py` 96%, `compose.py` 95%, `tenancy.py` 94%, `lifecycle.py` 91%, `semdiff.py` 100%.
- `ruff check .` clean, `mypy --strict prompt_vault` clean.

## What the new tests do

- Eight threads, each with its own connection, race to commit with `expected=`: version numbers are gap-free and unique, the chain verifies, and conflicts did occur.
- Six threads commit without `expected=`: 90 commits all land, chain intact.
- Fault injection at three points inside the write transaction (before insert, after insert, before commit): nothing partial is stored and the in-memory state is rebuilt from the database.
- SIGKILL of a committing subprocess, three rounds: every acknowledged commit survives and the chain verifies.
- Edited row and deleted middle row in the SQLite file: opening raises `IntegrityError`.
- Schema upgrade: a database is built by the code at commit 09b3151 (extracted with `git archive`, schema v1, no `user_version`), then opened with the current code. The chain bytes are unchanged, `kind` and `at` are backfilled, version 2 is recorded, and later commits work. A newer schema is refused and rows written by an older writer after upgrade are backfilled on open.
- JSONL import: the chain, heads and JSONL round-trip are byte-identical; edited, reordered, dropped-middle, garbage and truncated (against a published head) logs are rejected and nothing is written; a non-empty database refuses the import.
- Reads (`get`, `history`, `names`, `tags`, `events`, `head`, `size`, `deploy_log`) refresh from the database, tested across two connections.
- Tenancy, on both the in-memory and SQLite vaults: role ordering, immediate revocation (including a view made before the revocation), names that try to address another tenant (separators, `..`, NUL, empty), cross-tenant includes refused at commit and at compile (including text written underneath the view), author forced to the principal, events filtered to the tenant, 500 seeded random hostile names, and three tenants committing concurrently on separate connections.
- Grants as chain events: replayed by a new connection, revocation effective across connections at once, a tenant admin cannot grant outside its tenant or promote a writer, a forged grant row breaks the chain on open. Upgrade: a database built by the code at 36cec4e (`git archive`) opens with the new code, then takes grants (the SQLite schema did not change, grants are a new event type).
- Semantic diff: variables added, removed and retyped, includes added, removed and repinned, score symmetry and determinism, and a documented limit (a negation keeps a high score).
- Drift gate: structural change, similarity and evaluation score or regression refuse a release; the full diff and scores are in the deploy event, pass or fail.
- Rollback impact: dependants (transitive, newest versions) whose required variables change or that stop compiling block a rollback unless forced; pinned includes are unaffected; refused, forced and clear outcomes are events in the chain.
- 80 seeded random operations produce byte-identical JSONL to the in-memory vault.
- Random DAGs (seeded) never report a cycle, random back edges always do; a 5000-node chain does not overflow the stack.

## Benchmark (`python bench.py`)

Three runs, because the durable figures moved a lot between them with disk and CPU contention:

| | run 1 (load 1.03) | run 2 (load 1.3 to 1.5) | run 3 (load 1.06 to 1.29, after the schema work) |
|---|---|---|---|
| durable commits, synchronous=FULL | 3197/s (0.31 ms) | 286/s (3.49 ms) | 3561/s (0.28 ms) |
| 4 threads, 200 attempts with `expected=` | 197 won, 3 conflicts, 0.11 s | 196 won, 4 conflicts, 0.92 s | 200 won, 0 conflicts, 0.10 s |
| graph and cycle search, 2000 chained prompts | 5.3 ms | 8.6 ms | 3.5 ms |
| compile a 30-deep chain | 0.08 ms | 0.15 ms | 0.05 ms |

## Not run

- Power-loss testing (SIGKILL kills the process, not the machine; fsync behaviour of the disk is trusted).
- Downgrade (new schema opened by the old library is only checked for the row backfill, not exercised end to end).
- Python 3.10 to 3.12 (CI matrix covers them; only 3.13 was run here).
- Multi-process contention beyond threads and the single SIGKILL writer.

## Known limitations

- Gates run inside the write transaction and hold the write lock while they run. This is deliberate: the gate must judge the version that actually moves, so check and move cannot be separated. Other writers wait up to the 60 s busy timeout.
- Reads refresh from the database on every call, which costs one indexed query each.
- Tenancy grants are chain events only when `AccessPolicy(vault)` is used; the default `AccessPolicy()` keeps them in memory. The tenant namespace is a name prefix inside one shared log: it isolates the API, not the file. Anyone with the SQLite file can read every tenant. `admin` can also grant and revoke inside its own tenant. The first grant for a tenant has to come from code that holds the vault, not from a tenant view.
- The similarity score is lexical and order sensitive; see `prompt_vault/semdiff.py`. It flags large or structural edits and says nothing about behaviour.
- `safe_rollback` checks and then rolls back as separate writes, so a concurrent writer can change a dependant in between. Rollback impact is judged on required variables and compilation, not on behaviour.
- Reading a database that contains grant or rollback events with the 09b3151 or 36cec4e code was not tested; those versions ignore unknown event types in `_apply` by reading, but this was not run.
- An unpinned include follows the newest version. If two paths in one tree need different versions of a prompt, `compile` raises rather than choosing.
- Plain `commit` does not check for include cycles; `compose.commit_checked`, `closure_gate` and `graph` do.
- The SQLite file can be rebuilt wholesale with a fresh chain by someone with write access. Publish `head` outside the file to detect that.
- No schema migration of prompt config (only the SQLite schema is versioned). Stages and protected tags are global, not per tenant.
