"""Swappable storage for registrations, memory, and grants.

The default used by each module is in-memory. Join, authorization, and
memory share one persistent backend so a restart keeps the same ledger.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from acn.core.social.memory.record import MemoryEntry
    from acn.core.social.multi_tenant.key import TenantKey
    from acn.core.social.multi_tenant.lifecycle import Membership
    from acn.core.social.permissions.policy import Role, SubjectGrants


class SocialAgentStore(Protocol):
    def get_membership(self, key: TenantKey) -> Membership | None:
        """Return the saved membership, or none if this subject was never joined."""

    def put_membership(self, membership: Membership) -> None:
        """Insert or replace one membership."""

    def merge_join_membership(self, membership: Membership) -> Membership:
        """Insert or merge chat ids for an active join."""

    def get_memory(self, key: TenantKey) -> tuple[MemoryEntry, ...]:
        """Entries in write order. Empty when this subject has none."""

    def put_memory(self, key: TenantKey, entries: tuple[MemoryEntry, ...]) -> None:
        """Replace this subject's entries. An empty tuple clears the slice."""

    def mutate_memory(
        self,
        key: TenantKey,
        mutate: Callable[[tuple[MemoryEntry, ...]], tuple[MemoryEntry, ...]],
    ) -> tuple[MemoryEntry, ...]:
        """Read, transform, and write one subject's memory as one step."""

    def get_role(self, agent_id: str, name: str) -> Role | None:
        """Role definition for this landlord, or none."""

    def put_role(self, role: Role) -> None:
        """Insert or replace one landlord's role."""

    def get_grants(self, key: TenantKey) -> SubjectGrants | None:
        """Saved grants, or none if this subject has never been granted."""

    def put_grants(self, grants: SubjectGrants) -> None:
        """Insert or replace one subject's grants."""

    def mutate_grants(
        self,
        key: TenantKey,
        mutate: Callable[[SubjectGrants], SubjectGrants],
    ) -> SubjectGrants:
        """Read, transform, and write one subject's grants as one step."""

    def put_landlord(self, agent_id: str) -> None:
        """Record one landlord. Repeating the same id keeps the existing row."""

    def has_landlord(self, agent_id: str) -> bool:
        """True when this agent was registered. Memberships do not imply it."""

    def close(self) -> None:
        """Release the backend. In-memory close is a no-op."""
