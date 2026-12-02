"""Tenant isolation and roles over one shared vault.

Every prompt a tenant creates is stored as ``<tenant>/<name>`` in the underlying vault. A :class:`TenantView` is the only way a
principal touches it: names are validated so they can never contain the separator, every call checks the principal's role for
that tenant, the author recorded on a commit is always the authenticated principal (a caller-supplied one is ignored), the event
log is filtered to the tenant, and an include that points outside the tenant is refused at commit and at compile time.

Roles are ordered: ``reader`` < ``writer`` < ``releaser`` < ``admin``. Readers read, compile and render; writers also commit and
move unprotected tags; releasers also release (the gated, protected path) and roll back. ``admin`` currently equals ``releaser``
and is reserved for policy changes. The grants are held in memory by :class:`AccessPolicy`: they are not part of the hash chain.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from typing import Any

from . import compose, template
from .durable import DurableVault
from .gates import Gate
from .vault import PromptVault, Release, Version

ROLES = ("reader", "writer", "releaser", "admin")
_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
SEP = "/"


class AccessError(PermissionError):
    """The principal has no role for this tenant, a role too weak for the operation, or tried to reach outside the tenant."""


class AccessPolicy:
    """Grants held in memory, or, with ``vault``, recorded as events in the vault's hash chain (replayable, tamper evident)."""

    def __init__(self, vault: PromptVault | None = None) -> None:
        self._vault = vault
        self._grants: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def grant(self, principal: str, tenant: str, role: str, by: str = "") -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if not _TENANT.fullmatch(tenant):
            raise ValueError(f"bad tenant id {tenant!r}")
        if self._vault is not None:
            self._vault.grant(principal, tenant, role, by)
            return
        with self._lock:
            self._grants[(principal, tenant)] = role

    def revoke(self, principal: str, tenant: str, by: str = "") -> None:
        if self._vault is not None:
            self._vault.grant(principal, tenant, None, by)
            return
        with self._lock:
            self._grants.pop((principal, tenant), None)

    def role(self, principal: str, tenant: str) -> str | None:
        if self._vault is not None:
            if isinstance(self._vault, DurableVault):
                self._vault.refresh()  # a revocation by another connection applies immediately
            return self._vault.grants.get((principal, tenant))
        with self._lock:
            return self._grants.get((principal, tenant))


class _Scoped:
    """The slice of a vault one tenant can see, with bare names. compose.compile and friends run against this."""

    def __init__(self, view: TenantView) -> None:
        self._v = view

    def get(self, name: str, ref: int | str | None = None) -> Version:
        return self._v._vault.get(self._v._q(name), ref)

    def history(self, name: str) -> list[Version]:
        return self._v._vault.history(self._v._q(name))

    def names(self) -> list[str]:
        return self._v.names()


class TenantView:
    def __init__(self, vault: PromptVault, policy: AccessPolicy, principal: str, tenant: str) -> None:
        self._vault, self._policy, self.principal, self.tenant = vault, policy, principal, tenant
        if not _TENANT.fullmatch(tenant):
            raise AccessError(f"bad tenant id {tenant!r}")
        self._prefix = tenant + SEP

    # ---------------------------------------------------------------------------------------------------- checks
    def _need(self, role: str) -> None:
        """Checked on every call, so a revoked grant stops working immediately."""
        have = self._policy.role(self.principal, self.tenant)
        if have is None or ROLES.index(have) < ROLES.index(role):
            raise AccessError(f"{self.principal!r} needs {role!r} on {self.tenant!r}")

    def _q(self, name: str) -> str:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise AccessError(f"bad prompt name {name!r}: another tenant's names cannot be addressed")
        return self._prefix + name

    def _check_includes(self, text: str) -> None:
        for dep, _ in compose.includes(text):
            if not _NAME.fullmatch(dep):
                raise AccessError(f"include {dep!r} points outside tenant {self.tenant!r}")

    # ---------------------------------------------------------------------------------------------------- reading
    def names(self) -> list[str]:
        self._need("reader")
        return [n[len(self._prefix):] for n in self._vault.names() if n.startswith(self._prefix)]

    def get(self, name: str, ref: int | str | None = None) -> Version:
        self._need("reader")
        return self._bare(self._vault.get(self._q(name), ref))

    def history(self, name: str) -> list[Version]:
        self._need("reader")
        return [self._bare(v) for v in self._vault.history(self._q(name))]

    def _bare(self, v: Version) -> Version:
        from dataclasses import replace
        return replace(v, name=v.name[len(self._prefix):])

    def events(self) -> list[dict[str, Any]]:
        """Only this tenant's events. Policy events and other tenants' events are not shown."""
        self._need("reader")
        out = []
        for e in self._vault.events():
            if str(e.get("name", "")).startswith(self._prefix):
                out.append({**e, "name": e["name"][len(self._prefix):]})
        return out

    def render(self, name: str, ref: int | str | None = None, values: Mapping[str, Any] | None = None) -> str:
        self._need("reader")
        c = compose.compile(_Scoped(self), name, ref)  # type: ignore[arg-type]
        return template.render(c.text, dict(values or {}))

    def compile(self, name: str, ref: int | str | None = None) -> compose.Compiled:
        self._need("reader")
        return compose.compile(_Scoped(self), name, ref)  # type: ignore[arg-type]

    def impact(self, name: str) -> list[str]:
        self._need("reader")
        self._q(name)
        return compose.impact(_Scoped(self), name)  # type: ignore[arg-type]

    def grant(self, principal: str, role: str) -> None:
        """An admin of this tenant gives or changes a role within this tenant only. Recorded in the chain when the policy is."""
        self._need("admin")
        self._policy.grant(principal, self.tenant, role, self.principal)

    def revoke(self, principal: str) -> None:
        self._need("admin")
        self._policy.revoke(principal, self.tenant, self.principal)

    # ---------------------------------------------------------------------------------------------------- writing
    def commit(self, name: str, text: str, note: str = "", *, config: Mapping[str, Any] | None = None,
               expected: int | None = None) -> Version:
        self._need("writer")
        q = self._q(name)
        self._check_includes(text)
        extra: dict[str, Any] = {}
        if expected is not None:
            if not isinstance(self._vault, DurableVault):
                raise ValueError("expected= needs a DurableVault")
            extra["expected"] = expected
        return self._bare(self._vault.commit(q, text, note, config=config, author=self.principal, **extra))  # author is never caller-chosen

    def tag(self, name: str, tag: str, ref: int | str | None = None) -> Version:
        self._need("writer")
        return self._bare(self._vault.tag(self._q(name), tag, ref, self.principal))

    def release(self, name: str, tag: str, gate: Gate | None = None, ref: int | str | None = None) -> Release:
        self._need("releaser")
        return self._vault.release(self._q(name), tag, gate, ref, self.principal)

    def rollback(self, name: str, ref: int | str) -> Version:
        self._need("releaser")
        return self._bare(self._vault.rollback(self._q(name), ref, self.principal))
