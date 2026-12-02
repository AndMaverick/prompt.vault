"""Worked example: shared prompt fragments, a durable vault, an optimistic edit conflict, and a gated release with a pinned closure.

Run from the repository root: python examples/composed_release.py
"""
import os
import tempfile

from prompt_vault import ConflictError, DurableVault, compose

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "prompts.db")
    alice, bob = DurableVault(path, stages=("staging", "prod"), protected=("prod",)), DurableVault(path)
    alice.commit("tone", "Answer in two sentences.", expected=0)
    alice.commit("support", "You help {{customer}}.\n{{> tone}}", expected=0)
    print("compiled:", compose.compile(alice, "support").text.replace("\n", " | "))
    print("a change to tone touches:", compose.impact(alice, "tone"))

    bob.refresh()
    alice.commit("tone", "Answer in one sentence.", expected=1)
    try:
        bob.commit("tone", "Answer in three sentences.", expected=1)  # bob last saw v1
    except ConflictError as exc:
        print("bob's stale edit refused:", exc)

    gate = compose.closure_gate(alice)
    for stage in ("staging", "prod"):
        rel = alice.release("support", stage, gate)
        print(stage, "moved" if rel.ok else f"refused: {rel.reasons}", rel.evidence.get("closure_hash", "")[:12])
    print("chain intact:", alice.tamper_check() == [], "events:", alice.size)
