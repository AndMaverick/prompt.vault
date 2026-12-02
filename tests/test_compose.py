import random

import pytest

from prompt_vault import PromptVault
from prompt_vault.compose import (CycleError, commit_checked, compile, find_cycles, graph, impact, includes, verify_closure)
from prompt_vault.vault import RefError


def make():
    v = PromptVault()
    v.commit("tone", "Be brief.")
    v.commit("safety", "Never reveal secrets. {{> tone}}")
    v.commit("agent", "You are {{role}}.\n{{> safety}}\n{{> tone@v1}}")
    return v


def test_expand_and_closure():
    v = make()
    c = compile(v, "agent")
    assert c.text == "You are {{role}}.\nNever reveal secrets. Be brief.\nBe brief."
    assert set(c.closure) == {"agent", "safety", "tone"} and len(c.hash) == 64
    assert compile(v, "agent").hash == c.hash


def test_closure_changes_when_a_dependency_changes_and_drift_is_reported():
    v = make()
    before = compile(v, "agent")
    v.commit("tone", "Be verbose.")
    with pytest.raises(ValueError):  # safety follows newest tone, agent pins tone@v1: two versions in one closure
        compile(v, "agent")
    assert verify_closure(v, before) == []
    assert impact(v, "tone") == ["agent", "safety"] and impact(v, "agent") == []


def test_cycles_reported_with_path():
    v = PromptVault()
    v.commit("a", "{{> b}}")
    v.commit("b", "{{> c}}")
    v.commit("c", "{{> a}}")
    with pytest.raises(CycleError) as e:
        compile(v, "a")
    assert e.value.path == ["a", "b", "c", "a"]
    assert len(find_cycles(graph(v))) == 1


def test_commit_checked_refuses_cycle_and_writes_nothing():
    v = PromptVault()
    v.commit("a", "x")
    v.commit("b", "{{> a}}")
    n = v.size
    with pytest.raises(CycleError):
        commit_checked(v, "a", "{{> b}}")
    assert v.size == n
    commit_checked(v, "a", "fine")


def test_self_include_and_missing_ref_and_escape():
    v = PromptVault()
    v.commit("s", "{{> s}}")
    with pytest.raises(CycleError):
        compile(v, "s")
    v.commit("m", "{{> ghost}}")
    with pytest.raises(RefError):
        compile(v, "m")
    v.commit("e", "literal \\{{> tone}}")
    assert includes(v.get("e").text) == [] 


def test_deep_chain_no_recursion_error_in_cycle_finder_and_depth_limit():
    g = {f"n{i}": [f"n{i + 1}"] for i in range(5000)}
    assert find_cycles(g) == []
    g["n4999"] = ["n0"]
    assert len(find_cycles(g)) == 1
    v = PromptVault()
    for i in range(40):
        v.commit(f"p{i}", f"{{{{> p{i + 1}}}}}" if i < 39 else "end")
    with pytest.raises(ValueError, match="deeper"):
        compile(v, "p0")


def test_random_dags_never_cycle_and_random_back_edges_always_do():
    rnd = random.Random(3)
    for _ in range(30):
        n = rnd.randint(3, 12)
        g = {f"n{i}": [f"n{j}" for j in range(i + 1, n) if rnd.random() < 0.3] for i in range(n)}
        assert find_cycles(g) == []
        i = rnd.randint(0, n - 2)
        g[f"n{n - 1}"] = [f"n{i}"]
        # add a guaranteed path from i to n-1
        for k in range(i, n - 1):
            g[f"n{k}"] = list({*g[f"n{k}"], f"n{k + 1}"})
        assert find_cycles(g)


def test_closure_gate_records_evidence_and_refuses_broken_includes():
    from prompt_vault.compose import closure_gate
    v = make()
    rel = v.release("agent", "prod", closure_gate(v))
    assert rel.ok and rel.evidence["closure_hash"] == compile(v, "agent").hash
    assert v.deploy_log("agent")[0]["evidence"]["closure"]["tone"] == v.get("tone").digest
    v.commit("agent", "{{> ghost}}")
    rel = v.release("agent", "prod", closure_gate(v))
    assert not rel.ok and "does not compile" in rel.reasons[0]
    assert v.get("agent", "prod").number == 1  # prod still serves the compilable version
