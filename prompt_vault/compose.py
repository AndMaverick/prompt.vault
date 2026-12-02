"""Template composition: ``{{> name}}`` or ``{{> name@v2}}`` includes another prompt, with a dependency graph over the vault.

Includes without a pin follow the newest version. :func:`compile` expands the whole tree and returns a pinned closure, the exact
version digest of every prompt that went into the text, plus one hash of that closure, so a rendered prompt can be reproduced
or audited later. Cycles are detected with the path that causes them; :func:`impact` lists everything a change would touch.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from .gates import Gate, GateResult
from .vault import PromptVault, RefError, Version

INCLUDE = re.compile(r"(?<!\\)\{\{>\s*([A-Za-z0-9_.\-/]+)(?:@([A-Za-z0-9_]+))?\s*\}\}")
MAX_DEPTH = 32


class CycleError(ValueError):
    def __init__(self, path: list[str]) -> None:
        super().__init__("include cycle: " + " -> ".join(path))
        self.path = path


@dataclass(frozen=True)
class Compiled:
    text: str
    closure: dict[str, str] = field(default_factory=dict)  # prompt name -> version digest
    hash: str = ""


def includes(text: str) -> list[tuple[str, str | None]]:
    return [(m.group(1), m.group(2)) for m in INCLUDE.finditer(text)]


def dependencies(vault: PromptVault, name: str, ref: int | str | None = None) -> list[str]:
    seen: list[str] = []
    for dep, _ in includes(vault.get(name, ref).text):
        if dep not in seen:
            seen.append(dep)
    return seen


def graph(vault: PromptVault) -> dict[str, list[str]]:
    """Dependency edges from the newest version of every prompt."""
    return {n: dependencies(vault, n) for n in vault.names()}


def find_cycles(g: dict[str, list[str]]) -> list[list[str]]:
    """Every distinct cycle reachable in ``g`` (iterative DFS, so deep chains cannot overflow the stack)."""
    cycles: list[list[str]] = []
    state: dict[str, int] = {}
    for root in sorted(g):
        if state.get(root):
            continue
        stack = [(root, iter(g.get(root, [])))]
        path = [root]
        state[root] = 1
        while stack:
            node, it = stack[-1]
            for nxt in it:
                if state.get(nxt) == 1:
                    cyc = path[path.index(nxt):] + [nxt]
                    if not any(set(cyc) == set(c) for c in cycles):
                        cycles.append(cyc)
                elif not state.get(nxt):
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(g.get(nxt, []))))
                    break
            else:
                state[node] = 2
                path.pop()
                stack.pop()
    return cycles


def impact(vault: PromptVault, name: str) -> list[str]:
    """Every prompt that includes ``name``, directly or through others: what a change to ``name`` can alter."""
    g = graph(vault)
    rev: dict[str, set[str]] = {}
    for n, deps in g.items():
        for d in deps:
            rev.setdefault(d, set()).add(n)
    out, todo = set(), [name]
    while todo:
        for n in rev.get(todo.pop(), ()):
            if n not in out and n != name:
                out.add(n)
                todo.append(n)
    return sorted(out)


def closure_hash(closure: dict[str, str]) -> str:
    return hashlib.sha256("\n".join(f"{n}={d}" for n, d in sorted(closure.items())).encode()).hexdigest()


def compile(vault: PromptVault, name: str, ref: int | str | None = None) -> Compiled:  # noqa: A001
    closure: dict[str, str] = {}

    def expand(n: str, r: int | str | None, path: list[str]) -> str:
        if n in path:
            raise CycleError(path[path.index(n):] + [n])
        if len(path) >= MAX_DEPTH:
            raise ValueError(f"includes nested deeper than {MAX_DEPTH}")
        v = vault.get(n, r)
        if closure.setdefault(n, v.digest) != v.digest:
            raise ValueError(f"{n} is included at two different versions ({closure[n]} and {v.digest})")

        def sub(m: re.Match[str]) -> str:
            try:
                return expand(m.group(1), m.group(2), [*path, n])
            except RefError as exc:
                raise RefError(f"{n} includes {m.group(1)}: {exc}") from None

        return INCLUDE.sub(sub, v.text)

    text = expand(name, ref, [])
    return Compiled(text, dict(sorted(closure.items())), closure_hash(closure))


def verify_closure(vault: PromptVault, compiled: Compiled) -> list[str]:
    """What drifted since ``compiled`` was built: a missing prompt, or a digest the vault no longer holds."""
    problems = []
    for n, d in compiled.closure.items():
        try:
            if not any(v.digest == d for v in vault.history(n)):
                problems.append(f"{n}: version {d} is not in the vault")
        except RefError:
            problems.append(f"{n}: no longer in the vault")
    return problems


def commit_checked(vault: PromptVault, name: str, text: str, **kw: Any) -> Version:
    """Commit only if the new text would not create an include cycle. Refuses before anything is written."""
    g = graph(vault)
    g[name] = [d for d, _ in includes(text)]
    for cyc in find_cycles(g):
        if name in cyc:
            raise CycleError(cyc)
    return vault.commit(name, text, **kw)


def closure_gate(vault: PromptVault) -> Gate:
    """A release gate: the version must compile (no cycle, no missing include, no conflicting pins). The closure hash is recorded
    in the deploy event as evidence, so the log says exactly which dependency versions were live."""
    def gate(version: Version) -> GateResult:
        try:
            c = compile(vault, version.name, version.number)
        except (ValueError, LookupError) as exc:
            return GateResult(False, f"does not compile: {exc}")
        return GateResult(True, evidence={"closure": c.closure, "closure_hash": c.hash})

    gate.__name__ = "closure_gate"
    return gate
