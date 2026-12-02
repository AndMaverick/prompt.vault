# Status

Measured on 2026-12-02, Python 3.13, shared container (2 CPUs, other jobs running), ext4 disk.

## Size

- Product source (`git ls-files 'prompt_vault/*.py'`): 1254 physical lines, 1051 non-blank. New in this round: `durable.py` 146, `compose.py` 157, plus edits to `cli.py` and `__init__.py`.
- Tests (`git ls-files 'tests/*.py'`): 957 physical lines, 794 non-blank. New: `test_durable.py` 177, `test_compose.py` 105, one CLI test.

## Tests

- `python -m pytest -q`: 98 passed, 0 failed, 1.40 s. 78 of those are the original tests, unchanged. Load average at the start of the run: 1.31.
- Coverage (`coverage run --branch`): 97% total, `durable.py` 91%, `compose.py` 95%.
- `ruff check .` clean, `mypy --strict prompt_vault` clean.

## What the new tests do

- Eight threads, each with its own connection, race to commit with `expected=`: version numbers are gap-free and unique, the chain verifies, and conflicts did occur.
- Six threads commit without `expected=`: 90 commits all land, chain intact.
- Fault injection at three points inside the write transaction (before insert, after insert, before commit): nothing partial is stored and the in-memory state is rebuilt from the database.
- SIGKILL of a committing subprocess, three rounds: every acknowledged commit survives and the chain verifies.
- Edited row and deleted middle row in the SQLite file: opening raises `IntegrityError`.
- 80 seeded random operations produce byte-identical JSONL to the in-memory vault.
- Random DAGs (seeded) never report a cycle, random back edges always do; a 5000-node chain does not overflow the stack.

## Benchmark (`python bench.py`)

Two runs, because the durable figures moved a lot between them with disk and CPU contention:

| | run 1 (load 1.03) | run 2 (load 1.3 to 1.5) |
|---|---|---|
| durable commits, synchronous=FULL | 3197/s (0.31 ms) | 286/s (3.49 ms) |
| 4 threads, 200 attempts with `expected=` | 197 won, 3 conflicts, 0.11 s | 196 won, 4 conflicts, 0.92 s |
| graph and cycle search, 2000 chained prompts | 5.3 ms | 8.6 ms |
| compile a 30-deep chain | 0.08 ms | 0.15 ms |

## Not run

- Power-loss testing (SIGKILL kills the process, not the machine; fsync behaviour of the disk is trusted).
- Python 3.10 to 3.12 (CI matrix covers them; only 3.13 was run here).
- Multi-process contention beyond threads and the single SIGKILL writer.

## Known limitations

- Reads on a `DurableVault` see the state as of the last write or `refresh()`.
- Gates run inside the write transaction and hold the write lock while they run.
- An unpinned include follows the newest version. If two paths in one tree need different versions of a prompt, `compile` raises rather than choosing.
- Plain `commit` does not check for include cycles; `compose.commit_checked`, `closure_gate` and `graph` do.
- The SQLite file can be rebuilt wholesale with a fresh chain by someone with write access. Publish `head` outside the file to detect that.
- No migration from a JSONL file into a `.db` file yet, no tenant isolation, no schema migration of prompt config.
