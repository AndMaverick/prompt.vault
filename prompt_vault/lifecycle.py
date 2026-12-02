"""Release and rollback decisions that look at what a change does to others, with the evidence recorded in the chain."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from . import compose, semdiff, template
from .gates import Gate, GateResult
from .vault import PromptVault, Version


def drift_gate(vault: PromptVault, tag: str, *, min_similarity: float = 0.0, allow_structural: bool = False,
               score: Callable[[Version], float] | None = None, min_score: float | None = None, max_regression: float | None = None) -> Gate:
    """Compare a version with what ``tag`` points at now (or the version before it if the tag is new). Fails if the structure
    changed (variables or includes) unless ``allow_structural``, if the similarity is below ``min_similarity``, if ``score``
    (an evaluation run) is below ``min_score``, or if it fell by more than ``max_regression`` against the baseline. The whole
    semantic diff and the scores go into the deploy event as evidence, pass or fail."""

    def gate(version: Version) -> GateResult:
        base = vault.tags(version.name).get(tag)
        if base is None and version.number > 1:
            base = vault.get(version.name, version.number - 1)
        evidence: dict[str, object] = {"baseline": base.number if base else None}
        reasons: list[str] = []
        if base is not None:
            d = semdiff.semantic_diff(base.text, version.text)
            evidence["diff"] = d.to_dict()
            if d.structural and not allow_structural:
                reasons.append("structure changed (variables or includes)")
            if d.similarity < min_similarity:
                reasons.append(f"similarity {d.similarity:.3f} is below {min_similarity:.3f}")
        if score is not None:
            value = float(score(version))
            evidence["score"] = value
            if min_score is not None and value < min_score:
                reasons.append(f"score {value:.4g} is below {min_score:.4g}")
            if max_regression is not None and base is not None:
                before = float(score(base))
                evidence["baseline_score"] = before
                if before - value > max_regression:
                    reasons.append(f"score fell {before - value:.4g} from v{base.number}")
        return GateResult(not reasons, "; ".join(reasons), evidence)

    gate.name = "drift"  # type: ignore[attr-defined]
    return gate


def _required(text: str) -> set[str]:
    return {v.name for v in template.variables(text) if v.required}


class RollbackBlocked(RuntimeError):
    def __init__(self, broken: dict[str, str]) -> None:
        super().__init__("rollback would break: " + "; ".join(f"{n} ({why})" for n, why in sorted(broken.items())))
        self.broken = broken


@dataclass(frozen=True)
class _Overlay:
    """The vault as it would be after the rollback: unpinned reads of ``name`` see the target text."""
    vault: PromptVault
    name: str
    target: Version

    def get(self, name: str, ref: int | str | None = None) -> Version:
        v = self.vault.get(name, ref)
        return replace(v, text=self.target.text) if name == self.name and ref is None else v

    def history(self, name: str) -> list[Version]:
        return self.vault.history(name)

    def names(self) -> list[str]:
        return self.vault.names()


def rollback_impact(vault: PromptVault, name: str, ref: int | str) -> dict[str, str]:
    """Dependants (direct or transitive, newest versions) whose compiled prompt would stop compiling or would need different
    required variables if ``name`` were rolled back to ``ref``. Pinned includes are unaffected by a rollback, so they pass."""
    target = vault.get(name, ref)
    after = _Overlay(vault, name, target)
    broken: dict[str, str] = {}
    for dep in compose.impact(vault, name):
        try:
            now = compose.compile(vault, dep)
        except (ValueError, LookupError):
            continue  # already broken: not caused by this rollback
        try:
            then = compose.compile(after, dep)  # type: ignore[arg-type]
        except (ValueError, LookupError) as exc:
            broken[dep] = f"no longer compiles: {exc}"
            continue
        if _required(now.text) != _required(then.text):
            gained, lost = sorted(_required(then.text) - _required(now.text)), sorted(_required(now.text) - _required(then.text))
            broken[dep] = "required variables change" + (f", now needs {', '.join(gained)}" if gained else "") + (f", no longer uses {', '.join(lost)}" if lost else "")
    return broken


def safe_rollback(vault: PromptVault, name: str, ref: int | str, *, force: bool = False, by: str = "") -> Version:
    """Roll back unless that breaks dependants. The check is recorded in the chain either way (``rollback_check``: refused,
    forced or clear), with the broken dependants. Raises :class:`RollbackBlocked` when refused."""
    broken = rollback_impact(vault, name, ref)
    target = vault.get(name, ref)
    outcome = "clear" if not broken else "forced" if force else "refused"
    vault.note("rollback_check", name=name, target=target.number, outcome=outcome, broken=broken, by=by)
    if broken and not force:
        raise RollbackBlocked(broken)
    return vault.rollback(name, ref, by)
