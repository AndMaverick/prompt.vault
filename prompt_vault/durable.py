"""Crash-safe persistence and optimistic concurrency: the hash-chained log kept in SQLite (WAL, synchronous FULL).

Every mutation runs in one ``BEGIN IMMEDIATE`` transaction: the writer first replays whatever other writers appended since it last
looked, then checks its precondition, then appends. A writer that holds a stale view therefore cannot overwrite a newer one, and a
caller can pass ``expected`` to turn a lost race into a :class:`ConflictError` instead of a silent last-writer-wins.

Use one ``DurableVault`` per thread or process. Gates run inside the write transaction, so a slow gate holds the write lock.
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
_SCHEMA = "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, hash TEXT NOT NULL, body TEXT NOT NULL)"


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
        self._db.execute(_SCHEMA)
        self.refresh()
        stages, protected = tuple(stages), tuple(protected)
        if (stages or protected) and (stages, frozenset(protected)) != (self.stages, self.protected):
            self.configure(stages, protected)

    def close(self) -> None:
        self._db.close()

    # --------------------------------------------------------------------------------------------------- replay
    def _reset(self) -> None:
        self._versions, self._tags, self._events = {}, {}, []
        self.stages, self.protected = (), frozenset()

    def _sync(self) -> int:
        """Apply every event other writers appended after our newest one. Each is verified against the chain as it arrives."""
        rows = self._db.execute("SELECT seq, hash, body FROM events WHERE seq > ? ORDER BY seq", (len(self._events),)).fetchall()
        for seq, h, body in rows:
            event = json.loads(body)
            if seq != len(self._events) + 1 or event.get("seq") != seq:
                raise IntegrityError(f"event {seq}: out of sequence")
            if event.get("prev") != self.head:
                raise IntegrityError(f"event {seq}: does not follow the event before it")
            if _chain(event["prev"], {k: v for k, v in event.items() if k not in ("prev", "hash")}) != event.get("hash") or h != event["hash"]:
                raise IntegrityError(f"event {seq}: content does not match its hash")
            if event["type"] == "commit" and digest_of(event["text"], event.get("config")) != event["digest"]:
                raise IntegrityError(f"event {seq}: text does not match its digest")
            self._apply(event)
            self._events.append(event)
        return len(rows)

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
        self._db.execute("INSERT INTO events (seq, hash, body) VALUES (?, ?, ?)",
                         (event["seq"], event["hash"], json.dumps(event, sort_keys=True, ensure_ascii=False)))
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

    def configure(self, stages: Iterable[str] = (), protected: Iterable[str] = ()) -> None:
        return self._write(lambda: PromptVault.configure(self, stages, protected))

    def tamper_check(self) -> list[str]:
        """Re-verify the whole stored chain from the database, independent of what this process has in memory."""
        v = PromptVault()
        v._events = [json.loads(b) for (b,) in self._db.execute("SELECT body FROM events ORDER BY seq")]
        return v.verify()


__all__ = ["DurableVault", "ConflictError", "GENESIS"]
