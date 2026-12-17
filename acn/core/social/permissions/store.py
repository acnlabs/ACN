"""In-memory permission slices, one per ``TenantKey``.

Role definitions are keyed by landlord ``agent_id``. Grants live on the
subject's key. Every call opens the tenant scope first, so a subject who
has left cannot be granted or checked. Leaving does not delete grants.
Revoke does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from acn.core.social.multi_tenant.isolation import open_scope
from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import TenantDirectory
from acn.core.social.permissions.errors import PermissionDenied, PermissionNotHeld, UnknownRole
from acn.core.social.permissions.policy import Role, SubjectGrants, require_agent_id, require_name

if TYPE_CHECKING:
    from acn.core.social.persistence.protocol import SocialAgentStore


class InMemoryPermissionStore:
    def __init__(self, store: SocialAgentStore | None = None) -> None:
        if store is None:
            from acn.core.social.persistence import default_store

            store = default_store()
        self._store = store

    def define_role(
        self, agent_id: str, name: str, capabilities: frozenset[str] | set[str] | tuple[str, ...]
    ) -> Role:
        landlord = require_agent_id(agent_id)
        role_name = require_name(name, "role")
        caps = frozenset(require_name(item, "capability") for item in capabilities)
        role = Role(agent_id=landlord, name=role_name, capabilities=caps)
        self._store.put_role(role)
        return role

    def grant_role(self, directory: TenantDirectory, key: TenantKey, role: str) -> SubjectGrants:
        active = self._open(directory, key)
        role_name = require_name(role, "role")
        if self._store.get_role(active.agent_id, role_name) is None:
            raise UnknownRole(role_name)
        current = self._row(active)
        return self._save(active, roles=current.roles | {role_name}, capabilities=current.capabilities)

    def grant_capability(
        self, directory: TenantDirectory, key: TenantKey, capability: str
    ) -> SubjectGrants:
        active = self._open(directory, key)
        cap = require_name(capability, "capability")
        current = self._row(active)
        return self._save(active, roles=current.roles, capabilities=current.capabilities | {cap})

    def revoke_role(self, directory: TenantDirectory, key: TenantKey, role: str) -> SubjectGrants:
        active = self._open(directory, key)
        role_name = require_name(role, "role")
        current = self._row(active)
        if role_name not in current.roles:
            raise PermissionNotHeld(role_name)
        return self._save(active, roles=current.roles - {role_name}, capabilities=current.capabilities)

    def revoke_capability(
        self, directory: TenantDirectory, key: TenantKey, capability: str
    ) -> SubjectGrants:
        active = self._open(directory, key)
        cap = require_name(capability, "capability")
        current = self._row(active)
        if cap not in current.capabilities:
            raise PermissionNotHeld(cap)
        return self._save(active, roles=current.roles, capabilities=current.capabilities - {cap})

    def check(self, directory: TenantDirectory, key: TenantKey, action: str) -> bool:
        active = self._open(directory, key)
        action_name = require_name(action, "action")
        return action_name in self._effective(active)

    def require(self, directory: TenantDirectory, key: TenantKey, action: str) -> None:
        if not self.check(directory, key, action):
            raise PermissionDenied(require_name(action, "action"))

    def _open(self, directory: TenantDirectory, key: TenantKey) -> TenantKey:
        scope = open_scope(directory, key)
        scope.allow(key)
        return scope.key

    def _row(self, key: TenantKey) -> SubjectGrants:
        saved = self._store.get_grants(key)
        if saved is None:
            return SubjectGrants(key=key, roles=frozenset(), capabilities=frozenset())
        return saved

    def _save(
        self, key: TenantKey, *, roles: frozenset[str], capabilities: frozenset[str]
    ) -> SubjectGrants:
        row = SubjectGrants(key=key, roles=roles, capabilities=capabilities)
        self._store.put_grants(row)
        return row

    def _effective(self, key: TenantKey) -> frozenset[str]:
        row = self._row(key)
        caps = set(row.capabilities)
        for name in row.roles:
            role = self._store.get_role(key.agent_id, name)
            if role is not None:
                caps.update(role.capabilities)
        return frozenset(caps)
