import contextlib
import random
import threading

import pytest

from prompt_vault import PromptVault
from prompt_vault.durable import DurableVault
from prompt_vault.tenancy import AccessError, AccessPolicy, TenantView


@pytest.fixture(params=["memory", "durable"])
def world(request, tmp_path):
    vault = PromptVault(stages=("dev", "prod"), protected=("prod",)) if request.param == "memory" else DurableVault(
        str(tmp_path / "t.db"), stages=("dev", "prod"), protected=("prod",))
    pol = AccessPolicy()
    for who, tenant, role in [("ann", "acme", "admin"), ("bob", "acme", "reader"), ("cy", "acme", "writer"),
                              ("eve", "evil", "admin"), ("rel", "acme", "releaser")]:
        pol.grant(who, tenant, role)
    return vault, pol, lambda p, t: TenantView(vault, pol, p, t)


def test_roles(world):
    vault, pol, view = world
    ann, bob, cy, rel = view("ann", "acme"), view("bob", "acme"), view("cy", "acme"), view("rel", "acme")
    cy.commit("p", "hello")
    assert bob.get("p").text == "hello" and bob.names() == ["p"]
    with pytest.raises(AccessError):
        bob.commit("p", "no")
    cy.tag("p", "dev")
    with pytest.raises(AccessError):
        cy.release("p", "dev")  # writer cannot release
    assert rel.release("p", "dev").ok and ann.release("p", "prod").ok  # dev was live, so prod is reachable
    with pytest.raises(AccessError):
        cy.rollback("p", 1)


def test_no_grant_and_revocation_is_immediate(world):
    vault, pol, view = world
    view("cy", "acme").commit("p", "x")
    with pytest.raises(AccessError):
        view("cy", "other").get("p")
    pol.revoke("cy", "acme")
    with pytest.raises(AccessError):
        view("cy", "acme").names()
    cy = view("bob", "acme")
    pol.revoke("bob", "acme")
    with pytest.raises(AccessError):
        cy.get("p")  # a view created before the revocation does not keep working


def test_tenants_cannot_see_or_collide(world):
    vault, pol, view = world
    view("ann", "acme").commit("secret", "acme text")
    eve = view("eve", "evil")
    eve.commit("secret", "evil text")
    assert view("ann", "acme").get("secret").text == "acme text" and eve.get("secret").text == "evil text"
    assert eve.names() == ["secret"]
    assert all(e["name"] == "secret" for e in eve.events()) and len(eve.events()) == 1
    for bad in ["acme/secret", "../acme/secret", "acme\\secret", "", "a/b", "x\x00", "..", "/secret", "secret/", " secret"]:
        with pytest.raises(AccessError):
            eve.get(bad)
        with pytest.raises(AccessError):
            eve.commit(bad, "x")


def test_cross_tenant_include_refused_at_commit_and_compile(world):
    vault, pol, view = world
    view("ann", "acme").commit("secret", "acme only")
    eve = view("eve", "evil")
    for dep in ["acme/secret", "../acme/secret", "acme/secret@v1"]:
        with pytest.raises(AccessError):
            eve.commit("leak", f"x {{{{> {dep}}}}}")
    assert eve.names() == []
    # a text that slipped in underneath the view (written straight to the vault) still cannot compile across tenants
    vault.commit("evil/sneak", "{{> acme/secret}}")
    with pytest.raises(AccessError):
        eve.compile("sneak")
    with pytest.raises(AccessError):
        eve.render("sneak")
    # same bare name in two tenants resolves inside each tenant
    eve.commit("secret", "evil secret")
    eve.commit("page", "{{> secret}}")
    assert eve.render("page") == "evil secret"
    assert view("ann", "acme").impact("secret") == []


def test_author_cannot_be_forged_and_events_attribute_principal(world):
    vault, pol, view = world
    cy = view("cy", "acme")
    with pytest.raises(TypeError):
        cy.commit("p", "x", author="ann")  # type: ignore[call-arg]
    cy.commit("p", "x", "n")
    assert cy.get("p").author == "cy"


def test_unknown_role_and_bad_tenant_ids():
    pol = AccessPolicy()
    with pytest.raises(ValueError):
        pol.grant("a", "t", "root")
    for t in ["../x", "A", "a/b", "", "x" * 40]:
        with pytest.raises(ValueError):
            pol.grant("a", t, "reader")
        with pytest.raises(AccessError):
            TenantView(PromptVault(), pol, "a", t)


def test_random_adversarial_names_never_cross_tenants(world):
    vault, pol, view = world
    view("ann", "acme").commit("alpha", "acme alpha")
    eve, rnd = view("eve", "evil"), random.Random(11)
    alphabet = "./\\ab@{}>\x00 %-_"
    for _ in range(500):
        name = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 12)))
        with contextlib.suppress(AccessError, ValueError):  # a refusal is fine; leaking is not
            eve.commit(name, f"x {{{{> {name}}}}}")
    assert [n for n in vault.names() if not n.startswith("evil/")] == ["acme/alpha"]
    assert vault.get("acme/alpha").text == "acme alpha" and len(vault.history("acme/alpha")) == 1


def test_concurrent_tenants_stay_isolated(tmp_path):
    p = str(tmp_path / "c.db")
    pol = AccessPolicy()
    for t in ("t1", "t2", "t3"):
        pol.grant("u" + t, t, "writer")
    DurableVault(p).close()

    def work(t):
        v = TenantView(DurableVault(p), pol, "u" + t, t)
        for i in range(20):
            v.commit("p", f"{t} {i}")

    ts = [threading.Thread(target=work, args=(t,)) for t in ("t1", "t2", "t3")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    for t in ("t1", "t2", "t3"):
        v = TenantView(DurableVault(p), pol, "u" + t, t)
        assert [x.text for x in v.history("p")] == [f"{t} {i}" for i in range(20)] and all(x.author == "u" + t for x in v.history("p"))
