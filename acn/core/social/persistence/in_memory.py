"""Process-local store. This is the default backend."""

from __future__ import annotations

from acn.core.social.memory.record import MemoryEntry
from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import Membership
from acn.core.social.permissions.policy import Role, SubjectGrants


class InMemorySocialAgentStore:
    def __init__(self) -> None:
        self._memberships: dict[TenantKey, Membership] = {}
        self._memory: dict[TenantKey, tuple[MemoryEntry, ...]] = {}
        self._roles: dict[tuple[str, str], Role] = {}
        self._grants: dict[TenantKey, SubjectGrants] = {}
        self._landlords: set[str] = set()

    def get_membership(self, key: TenantKey) -> Membership | None:
        return self._memberships.get(key)

    def put_membership(self, membership: Membership) -> None:
        self._memberships[membership.key] = membership

    def get_memory(self, key: TenantKey) -> tuple[MemoryEntry, ...]:
        return self._memory.get(key, ())

    def put_memory(self, key: TenantKey, entries: tuple[MemoryEntry, ...]) -> None:
        if entries:
            self._memory[key] = entries
        else:
            self._memory.pop(key, None)

    def get_role(self, agent_id: str, name: str) -> Role | None:
        return self._roles.get((agent_id, name))

    def put_role(self, role: Role) -> None:
        self._roles[(role.agent_id, role.name)] = role

    def get_grants(self, key: TenantKey) -> SubjectGrants | None:
        return self._grants.get(key)

    def put_grants(self, grants: SubjectGrants) -> None:
        self._grants[grants.key] = grants

    def put_landlord(self, agent_id: str) -> None:
        self._landlords.add(agent_id)

    def has_landlord(self, agent_id: str) -> bool:
        return agent_id in self._landlords

    def close(self) -> None:
        return None
