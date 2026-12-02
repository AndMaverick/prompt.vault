"""Structural and semantic diff between two prompt versions, over the template's parts rather than its raw lines.

A prompt is parsed into nodes: words of literal text, ``{{variable|default}}`` placeholders and ``{{> include@ref}}`` includes.
The diff reports variables added, removed or retyped (required to optional, or a different default), include changes (added,
removed, repinned), and a similarity score in [0, 1].

The score is deterministic: the average of difflib's ratio taken in both directions over the node sequences, with every
variable or include node counted as one node and text counted word by word. Limits: it is lexical, not semantic (a rewording
that keeps no words scores low, a one-word negation scores high), it is order sensitive, and it says nothing about model
behaviour. Use it to flag unusually large or structural edits, and rely on evaluations for what the edit does.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass
from typing import Any

from . import compose, template

_TOKEN = re.compile(compose.INCLUDE.pattern + "|" + template.PLACEHOLDER.pattern)


@dataclass(frozen=True)
class SemDiff:
    variables_added: tuple[str, ...]
    variables_removed: tuple[str, ...]
    variables_retyped: tuple[tuple[str, str, str], ...]  # name, before ("required" or "default:x"), after
    includes_added: tuple[str, ...]
    includes_removed: tuple[str, ...]
    includes_repinned: tuple[tuple[str, str, str], ...]
    similarity: float

    @property
    def structural(self) -> bool:
        """True if callers or dependants can be affected: required variables changed or the include graph changed."""
        return bool(self.variables_added or self.variables_removed or self.variables_retyped or self.includes_added
                    or self.includes_removed or self.includes_repinned)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def nodes(text: str) -> list[str]:
    out: list[str] = []
    pos = 0
    for m in _TOKEN.finditer(text):
        out.extend(text[pos:m.start()].split())
        out.append(f"<include {m.group(1)}@{m.group(2) or ''}>" if m.group(1) else f"<var {m.group(3)}>")
        pos = m.end()
    out.extend(text[pos:].split())
    return out


def _kind(default: str | None) -> str:
    return "required" if default is None else f"default:{default}"


def semantic_diff(old: str, new: str) -> SemDiff:
    ov = {v.name: _kind(v.default) for v in template.variables(old)}
    nv = {v.name: _kind(v.default) for v in template.variables(new)}
    oi = {n: r or "" for n, r in compose.includes(old)}
    ni = {n: r or "" for n, r in compose.includes(new)}
    a, b = nodes(old), nodes(new)
    if not a and not b:
        sim = 1.0
    else:
        sim = (difflib.SequenceMatcher(a=a, b=b, autojunk=False).ratio() + difflib.SequenceMatcher(a=b, b=a, autojunk=False).ratio()) / 2
    return SemDiff(
        tuple(sorted(set(nv) - set(ov))), tuple(sorted(set(ov) - set(nv))),
        tuple((n, ov[n], nv[n]) for n in sorted(set(ov) & set(nv)) if ov[n] != nv[n]),
        tuple(sorted(set(ni) - set(oi))), tuple(sorted(set(oi) - set(ni))),
        tuple((n, oi[n], ni[n]) for n in sorted(set(oi) & set(ni)) if oi[n] != ni[n]), round(sim, 6))
