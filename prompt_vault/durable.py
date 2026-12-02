"""Crash-safe persistence and optimistic concurrency: the hash-chained log kept in SQLite (WAL, synchronous FULL).

Every mutation runs in one ``BEGIN IMMEDIATE`` transaction: the writer first replays whatever other writers appended since it last
looked, then checks its precondition, then appends. A writer that holds a stale view therefore cannot overwrite a newer one, and a
caller can pass ``expected`` to turn a lost race into a :class:`ConflictError` instead of a silent last-writer-wins.

Use one ``DurableVault`` per thread or process. Reads refresh from the database first, so they see other writers' committed events.
Gates run inside the write transaction (the gate must judge the version that will actually move, so the check and the move cannot
be separated); a slow gate holds the write lock and other writers wait up to the 60 s busy timeout.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any, TypeVar

from .gates import Gate
from .vault import GENESIS, IntegrityError, PromptVault, Release, Version, _chain, digest_of


class ConflictError(RuntimeError):
    """The prompt changed since the caller last read it (optimistic concurrency check failed)."""


T = TypeVar("T")
SCHEMA_VERSION = 2
_V1 = "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, hash TEXT NOT NULL, body TEXT NOT NULL)"


class SchemaError(RuntimeError):
    """The database was written by a newer version of this library than the one opening it."""


def _migrate(db: sqlite3.Connection) -> None:
    """Bring the file to SCHEMA_VERSION in one transaction. v1 (no user_version) had only seq, hash, body. v2 adds the queryable
    columns ``kind`` and ``at`` and backfills them from each event body; the chain itself is never touched."""
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SchemaError(f"database schema v{version} is newer than this library (v{SCHEMA_VERSION})")
        db.execute(_V1)
        if version < 2:
            cols = {r[1] for r in db.execute("PRAGMA table_info(events)")}
            for col in ("kind", "at"):
                if col not in cols:
                    db.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
        # rows written by an older library after an upgrade have NULL columns: fill them every time we open
        for seq, body in db.execute("SELECT seq, body FROM events WHERE kind IS NULL").fetchall():
            e = json.loads(body)
            db.execute("UPDATE events SET kind=?, at=? WHERE seq=?", (e.get("type"), e.get("at"), seq))
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


class DurableVault(PromptVault):
    def __init__(self, path: str, stages: Iterable[str] = (), protected: Iterable[str] = (), clock: Callable[[], datetime] | None = None,
                 fault: Callable[[str], None] | None = None) -> None:
        super().__init__(clock=clock)
        self.path = path
        self._fault = fault  # test hook: called with a stage name inside the transaction, may raise to simulate a crash
        self._lock = threading.RLock()
        self._depth = 0
        self._db = sqlite3.connect(path, isolation_level=None, timeout=60, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        _migrate(self._db)
        self.refresh()
        stages, protected = tuple(stages), tuple(protected)
        if (stages or protected) and (stages, frozenset(protected)) != (self.stages, self.protected):
            self.configure(stages, protected)

    def close(self) -> None:
        self._db.close()

    # --------------------------------------------------------------------------------------------------- replay
    def _reset(self) -> None:
        self._versions, self._tags, self._events, self.grants = {}, {}, [], {}
        self.stages, self.protected = (), frozenset()

    def _sync(self) -> int:
        """Apply every event other writers appended after our newest one. Each is verified against the chain as it arrives."""
        rows = self._db.execute("SELECT seq, hash, body FROM events WHERE seq > ? ORDER BY seq", (len(self._events),)).fetchall()
        for seq, h, body in rows:
            event = json.loads(body)
            if seq != len(self._events) + 1 or event.get("seq") != seq:
                raise IntegrityError(f"event {seq}: out of sequence")
            if event.get("prev") != (self._events[-1]["hash"] if self._events else GENESIS):
                raise IntegrityError(f"event {seq}: does not follow the event before it")
            if _chain(event["prev"], {k: v for k, v in event.items() if k not in ("prev", "hash")}) != event.get("hash") or h != event["hash"]:
                raise IntegrityError(f"event {seq}: content does not match its hash")
            if event["type"] == "commit" and digest_of(event["text"], event.get("config")) != event["digest"]:
                raise IntegrityError(f"event {seq}: text does not match its digest")
            self._apply(event)
            self._events.append(event)
        return len(rows)

    @property
    def schema_version(self) -> int:
        return int(self._db.execute("PRAGMA user_version").fetchone()[0])

    # ----------------------------------------------------------------------------------------------- fresh reads
    def _fresh(self) -> None:
        if not self._depth:
            self.refresh()

    @property
    def head(self) -> str:
        self._fresh()
        return super().head

    @property
    def size(self) -> int:
        self._fresh()
        return len(self._events)

    def get(self, name: str, ref: int | str | None = None) -> Version:
        self._fresh()
        return super().get(name, ref)

    def history(self, name: str) -> list[Version]:
        self._fresh()
        return super().history(name)

    def names(self) -> list[str]:
        self._fresh()
        return super().names()

    def tags(self, name: str) -> dict[str, Version]:
        self._fresh()
        return super().tags(name)

    def events(self) -> list[dict[str, Any]]:
        self._fresh()
        return super().events()

    def deploy_log(self, name: str | None = None, tag: str | None = None, passed: bool | None = None) -> list[dict[str, Any]]:
        self._fresh()
        return super().deploy_log(name, tag, passed)

    def import_jsonl(self, text: str, expected_head: str | None = None) -> int:
        """Load an exported log into this (empty) database, keeping every hash, so the chain verifies exactly as it did in the
        file. The log is verified first (as :meth:`PromptVault.from_jsonl` does); a log that was edited, reordered or truncated
        against ``expected_head`` is refused and nothing is written. Returns the number of events imported."""
        source = PromptVault.from_jsonl(text, expected_head=expected_head)
        def go() -> int:
            if self._events:
                raise ValueError("import needs an empty database")
            for e in source._events:
                self._db.execute("INSERT INTO events (seq, hash, body, kind, at) VALUES (?, ?, ?, ?, ?)",
                                 (e["seq"], e["hash"], json.dumps(e, sort_keys=True, ensure_ascii=False), e["type"], e["at"]))
            self._sync()
            return len(source._events)
        return self._write(go)

    def refresh(self) -> int:
        """Pick up other writers' events. Returns how many were applied."""
        with self._lock:
            try:
                return self._sync()
            except IntegrityError:
                self._reset()
                raise

    # --------------------------------------------------------------------------------------------------- writing
    def _record(self, event: dict[str, Any]) -> dict[str, Any]:
        event = super()._record(event)
        if self._fault:
            self._fault("before_insert")
        self._db.execute("INSERT INTO events (seq, hash, body, kind, at) VALUES (?, ?, ?, ?, ?)",
                         (event["seq"], event["hash"], json.dumps(event, sort_keys=True, ensure_ascii=False), event["type"], event["at"]))
        if self._fault:
            self._fault("after_insert")
        return event

    def _write(self, fn: Callable[[], T]) -> T:
        with self._lock:
            if self._depth:
                return fn()
            self._db.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                self._sync()
                out = fn()
                if self._fault:
                    self._fault("before_commit")
                self._db.execute("COMMIT")
                return out
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                finally:
                    self._reset()
                    self._sync()  # local state is rebuilt from what is durable, never from what was attempted
                raise
            finally:
                self._depth = 0

    def commit(self, name: str, text: str, note: str = "", *, config: Mapping[str, Any] | None = None, author: str = "",
               expected: int | None = None) -> Version:
        """As :meth:`PromptVault.commit`. ``expected`` is the version number the caller last saw (0 for a new prompt):
        if the prompt has moved on, :class:`ConflictError` is raised and nothing is written."""
        def go() -> Version:
            if expected is not None:
                have = len(self._versions.get(name, []))
                if have != expected:
                    raise ConflictError(f"{name}: expected v{expected} to be newest but it is v{have}")
            return PromptVault.commit(self, name, text, note, config=config, author=author)
        return self._write(go)

    def tag(self, name: str, tag: str, ref: int | str | None = None, by: str = "") -> Version:
        return self._write(lambda: PromptVault.tag(self, name, tag, ref, by))

    def release(self, name: str, tag: str, gate: Gate | None = None, ref: int | str | None = None, by: str = "") -> Release:
        return self._write(lambda: PromptVault.release(self, name, tag, gate, ref, by))

    def rollback(self, name: str, ref: int | str, by: str = "") -> Version:
        return self._write(lambda: PromptVault.rollback(self, name, ref, by))

    def grant(self, principal: str, tenant: str, role: str | None, by: str = "") -> None:
        return self._write(lambda: PromptVault.grant(self, principal, tenant, role, by))

    def note(self, kind: str, **fields: Any) -> dict[str, Any]:
        return self._write(lambda: PromptVault.note(self, kind, **fields))

    def configure(self, stages: Iterable[str] = (), protected: Iterable[str] = ()) -> None:
        return self._write(lambda: PromptVault.configure(self, stages, protected))

    def tamper_check(self) -> list[str]:
        """Re-verify the whole stored chain from the database, independent of what this process has in memory."""
        v = PromptVault()
        v._events = [json.loads(b) for (b,) in self._db.execute("SELECT body FROM events ORDER BY seq")]
        return v.verify()


__all__ = ["DurableVault", "ConflictError", "GENESIS"]
