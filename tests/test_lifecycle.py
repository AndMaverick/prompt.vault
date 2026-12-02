import sqlite3
import subprocess
import sys

import pytest

from prompt_vault import PromptVault
from prompt_vault.durable import DurableVault
from prompt_vault.lifecycle import RollbackBlocked, drift_gate, rollback_impact, safe_rollback
from prompt_vault.semdiff import nodes, semantic_diff
from prompt_vault.tenancy import AccessError, AccessPolicy, TenantView

ROOT = __file__.rsplit("/tests/", 1)[0]


# ------------------------------------------------------------------------------------------------ grants in the chain
def test_grants_are_chain_events_and_replay(tmp_path):
    p = str(tmp_path / "g.db")
    v = DurableVault(p)
    pol = AccessPolicy(v)
    pol.grant("ann", "acme", "admin", by="root")
    pol.grant("bob", "acme", "reader")
    ann = TenantView(v, pol, "ann", "acme")
    ann.commit("p", "x")
    ann.revoke("bob")
    v2 = DurableVault(p)  # a new process sees the same grants, replayed from the log
    pol2 = AccessPolicy(v2)
    assert pol2.role("ann", "acme") == "admin" and pol2.role("bob", "acme") is None
    assert [e["role"] for e in v2.events() if e["type"] == "grant"] == ["admin", "reader", None]
    assert v2.verify() == [] and v2.tamper_check() == []


def test_forged_grant_row_breaks_the_chain(tmp_path):
    p = str(tmp_path / "g.db")
    v = DurableVault(p)
    AccessPolicy(v).grant("bob", "acme", "reader")
    v.close()
    db = sqlite3.connect(p)
    body, = db.execute("SELECT body FROM events WHERE kind='grant'").fetchone()
    db.execute("UPDATE events SET body=? WHERE kind='grant'", (body.replace('"reader"', '"admin"'),))
    db.commit()
    db.close()
    from prompt_vault.vault import IntegrityError
    with pytest.raises(IntegrityError):
        DurableVault(p)


def test_tenant_admin_scope_and_revocation_across_connections(tmp_path):
    p = str(tmp_path / "g.db")
    a, b = DurableVault(p), DurableVault(p)
    pol_a, pol_b = AccessPolicy(a), AccessPolicy(b)
    pol_a.grant("ann", "acme", "admin")
    pol_a.grant("cy", "acme", "writer")
    pol_a.grant("eve", "evil", "admin")
    with pytest.raises(AccessError):
        TenantView(a, pol_a, "cy", "acme").grant("cy", "admin")  # a writer cannot promote itself
    with pytest.raises(AccessError):
        TenantView(a, pol_a, "eve", "acme").grant("eve", "admin")  # admin elsewhere is not admin here
    cy_b = TenantView(b, pol_b, "cy", "acme")
    cy_b.commit("p", "x")
    TenantView(a, pol_a, "ann", "acme").revoke("cy")
    with pytest.raises(AccessError):
        cy_b.commit("p", "y")  # revoked on another connection, effective at once


def test_upgrade_from_36cec4e_then_grants(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    tar = subprocess.run(["git", "archive", "36cec4e", "prompt_vault"], cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(old)], input=tar, check=True)
    path = str(tmp_path / "old.db")
    code = f"from prompt_vault.durable import DurableVault\nv = DurableVault({path!r})\nv.commit('a','one')\nv.commit('a','two')\n"
    subprocess.run([sys.executable, "-c", code], cwd=old, check=True, env={"PYTHONPATH": str(old), "PATH": ""})
    v = DurableVault(path)
    AccessPolicy(v).grant("ann", "acme", "admin")
    assert v.history("a")[-1].text == "two" and v.tamper_check() == [] and v.schema_version == 2
    assert AccessPolicy(DurableVault(path)).role("ann", "acme") == "admin"


# ---------------------------------------------------------------------------------------------------- semantic diff
def test_semdiff_variables_includes_and_score():
    d = semantic_diff("Hi {{a}} {{> t}} {{c|1}}", "Hi {{a|x}} {{> t@v2}} {{b}}")
    assert d.variables_added == ("b",) and d.variables_removed == ("c",)
    assert d.variables_retyped == (("a", "required", "default:x"),) and d.includes_repinned == (("t", "", "v2"),) and d.structural
    assert semantic_diff("a b c", "a b c").similarity == 1.0 and not semantic_diff("a  b\nc", "a b c").structural
    assert semantic_diff("", "").similarity == 1.0 and semantic_diff("a b", "x y").similarity == 0.0
    s = semantic_diff("one two three four", "one two three five")
    assert s == semantic_diff("one two three four", "one two three five") and 0.7 < s.similarity < 0.8
    assert semantic_diff("a b c d", "d c b a").similarity == semantic_diff("d c b a", "a b c d").similarity  # symmetric
    assert nodes("x \\{{y}} {{z}}") == ["x", "\\{{y}}", "<var z>"]


def test_semdiff_limit_a_negation_scores_high():
    assert semantic_diff("Always answer the user honestly", "Never answer the user honestly").similarity > 0.7  # documented limit


# ------------------------------------------------------------------------------------------------------ drift gate
def test_drift_gate_records_decision_and_evidence_in_chain():
    v = PromptVault()
    v.commit("p", "Answer {{q}} politely.")
    assert v.release("p", "prod", drift_gate(v, "prod")).ok
    v.commit("p", "Answer {{q}} politely and briefly.")
    scores = {1: 0.9, 2: 0.92, 3: 0.7}
    gate = drift_gate(v, "prod", min_similarity=0.5, score=lambda x: scores[x.number], min_score=0.8, max_regression=0.05)
    assert v.release("p", "prod", gate).ok
    v.commit("p", "Answer {{q}} {{tone}} politely and briefly.")
    rel = v.release("p", "prod", gate)
    assert not rel.ok and "structure changed" in rel.reasons[0] and "score 0.7" in rel.reasons[0]
    e = v.deploy_log("p")[-1]
    assert e["passed"] is False and e["evidence"]["diff"]["variables_added"] == ["tone"] and e["evidence"]["baseline_score"] == 0.92
    assert v.get("p", "prod").number == 2 and v.verify() == []
    assert v.release("p", "prod", drift_gate(v, "prod", allow_structural=True)).ok


# ----------------------------------------------------------------------------------------------- rollback with impact
def _graph():
    v = PromptVault()
    v.commit("tone", "Be brief.")
    v.commit("tone", "Be brief for {{audience}}.")
    v.commit("agent", "Hi {{> tone}}")
    v.commit("top", "{{> agent}}")
    v.commit("pinned", "{{> tone@v2}}")
    return v


def test_rollback_blocked_by_dependents_and_recorded():
    v = _graph()
    assert set(rollback_impact(v, "tone", 1)) == {"agent", "top"}  # pinned is unaffected
    with pytest.raises(RollbackBlocked) as e:
        safe_rollback(v, "tone", 1, by="ann")
    assert set(e.value.broken) == {"agent", "top"} and v.get("tone").number == 2
    chk = [x for x in v.events() if x["type"] == "rollback_check"]
    assert chk[-1]["outcome"] == "refused" and set(chk[-1]["broken"]) == {"agent", "top"} and v.verify() == []


def test_forced_and_clear_rollbacks_recorded():
    v = _graph()
    assert safe_rollback(v, "tone", 1, force=True, by="ann").number == 3
    assert [x["outcome"] for x in v.events() if x["type"] == "rollback_check"] == ["forced"]
    v.commit("lone", "a")
    v.commit("lone", "b")
    assert safe_rollback(v, "lone", 1).text == "a"
    assert [x["outcome"] for x in v.events() if x["type"] == "rollback_check"][-1] == "clear"


def test_rollback_to_text_that_breaks_compile_and_durable_chain(tmp_path):
    d = DurableVault(str(tmp_path / "r.db"))
    d.commit("x", "{{> ghost}}")
    d.commit("x", "fine")
    d.commit("y", "{{> x}}")
    with pytest.raises(RollbackBlocked, match="no longer compiles"):
        safe_rollback(d, "x", 1)
    assert d.tamper_check() == [] and DurableVault(str(tmp_path / "r.db")).get("x").text == "fine"
