"""Process-local store. This is the default backend."""

from __future__ import annotations

import threading
from collections.abc import Callable

from acn.core.social.memory.record import MemoryEntry
from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import Membership
from acn.core.social.permissions.policy import Role, SubjectGrants


def _empty_grants(key: TenantKey) -> SubjectGrants:
    return SubjectGrants(key=key, roles=frozenset(), capabilities=frozenset())


class InMemorySocialAgentStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._memberships: dict[TenantKey, Membership] = {}
        self._memory: dict[TenantKey, tuple[MemoryEntry, ...]] = {}
        self._roles: dict[tuple[str, str], Role] = {}
        self._grants: dict[TenantKey, SubjectGrants] = {}
        self._landlords: set[str] = set()

    def get_membership(self, key: TenantKey) -> Membership | None:
        with self._lock:
            return self._memberships.get(key)

    def merge_join_membership(self, membership: Membership) -> Membership:
        with self._lock:
            current = self._memberships.get(membership.key)
            chat_ids = membership.chat_ids
            if current is not None and current.status is membership.status:
                chat_ids = current.chat_ids | membership.chat_ids
            merged = Membership(
                key=membership.key,
                status=membership.status,
                chat_ids=chat_ids,
            )
            self._memberships[membership.key] = merged
            return merged

    def put_membership(self, membership: Membership) -> None:
        with self._lock:
            self._memberships[membership.key] = membership

    def get_memory(self, key: TenantKey) -> tuple[MemoryEntry, ...]:
        with self._lock:
            return self._memory.get(key, ())

    def put_memory(self, key: TenantKey, entries: tuple[MemoryEntry, ...]) -> None:
        with self._lock:
            self._put_memory_unlocked(key, entries)

    def mutate_memory(
        self,
        key: TenantKey,
        mutate: Callable[[tuple[MemoryEntry, ...]], tuple[MemoryEntry, ...]],
    ) -> tuple[MemoryEntry, ...]:
        with self._lock:
            updated = mutate(self._memory.get(key, ()))
            self._put_memory_unlocked(key, updated)
            return updated

    def get_role(self, agent_id: str, name: str) -> Role | None:
        with self._lock:
            return self._roles.get((agent_id, name))

    def put_role(self, role: Role) -> None:
        with self._lock:
            self._roles[(role.agent_id, role.name)] = role

    def get_grants(self, key: TenantKey) -> SubjectGrants | None:
        with self._lock:
            return self._grants.get(key)

    def put_grants(self, grants: SubjectGrants) -> None:
        with self._lock:
            self._grants[grants.key] = grants

    def mutate_grants(
        self,
        key: TenantKey,
        mutate: Callable[[SubjectGrants], SubjectGrants],
    ) -> SubjectGrants:
        with self._lock:
            current = self._grants.get(key, _empty_grants(key))
            updated = mutate(current)
            self._grants[key] = updated
            return updated

    def put_landlord(self, agent_id: str) -> None:
        with self._lock:
            self._landlords.add(agent_id)

    def has_landlord(self, agent_id: str) -> bool:
        with self._lock:
            return agent_id in self._landlords

    def close(self) -> None:
        return None

    def _put_memory_unlocked(
        self, key: TenantKey, entries: tuple[MemoryEntry, ...]
    ) -> None:
        if entries:
            self._memory[key] = entries
        else:
            self._memory.pop(key, None)
