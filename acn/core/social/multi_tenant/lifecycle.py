"""Join and leave for one subject on one landlord agent.

The directory is the thin-layer register. The default backend is in-memory.
Pass a store to keep memberships across restarts. It does not write the
agent record, and it does not store transcripts.
``chat_id`` values remembered here are pointers back to the gateway room.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from acn.core.social.multi_tenant.errors import MembershipError
from acn.core.social.multi_tenant.key import SubjectKind, TenantKey, _require_agent_uuid
from acn.core.social.multi_tenant.resolve import require_chat_id

if TYPE_CHECKING:
    from acn.core.social.persistence.protocol import SocialAgentStore


class MembershipStatus(StrEnum):
    ACTIVE = "active"
    LEFT = "left"


@dataclass(frozen=True, slots=True)
class Membership:
    key: TenantKey
    status: MembershipStatus
    chat_ids: frozenset[str]


class TenantDirectory:
    """Subjects registered on one process for any landlord ``agent_id``."""

    def __init__(self, store: SocialAgentStore | None = None) -> None:
        if store is None:
            from acn.core.social.persistence import default_store

            store = default_store()
        self._store = store

    def get(self, key: TenantKey) -> Membership | None:
        return self._store.get_membership(key)

    def require_active(self, key: TenantKey) -> Membership:
        row = self._store.get_membership(key)
        if row is None or row.status is not MembershipStatus.ACTIVE:
            raise MembershipError("subject is not active on this agent")
        return row

    def register_landlord(self, agent_id: str) -> str:
        """Record this agent as a landlord. Does not create a subject."""
        canonical = _require_agent_uuid(agent_id, "agent_id")
        self._store.put_landlord(canonical)
        return canonical

    def landlord_registered(self, agent_id: str) -> bool:
        canonical = _require_agent_uuid(agent_id, "agent_id")
        return self._store.has_landlord(canonical)

    def join(self, key: TenantKey, *, chat_id: str | None = None) -> Membership:
        if not self.landlord_registered(key.agent_id):
            raise MembershipError("landlord is not registered")
        if key.subject.kind is SubjectKind.AGENT and key.subject.id == key.agent_id:
            raise MembershipError("agent cannot join itself")

        if key.subject.kind is SubjectKind.HUMAN:
            if chat_id is None:
                raise MembershipError("human join requires chat_id")
            added = frozenset({require_chat_id(chat_id)})
        elif chat_id is None:
            added = frozenset()
        else:
            added = frozenset({require_chat_id(chat_id)})

        current = self._store.get_membership(key)
        if current is not None and current.status is MembershipStatus.ACTIVE:
            added = current.chat_ids | added

        row = Membership(key=key, status=MembershipStatus.ACTIVE, chat_ids=added)
        merge = getattr(self._store, "merge_join_membership", None)
        if callable(merge):
            return merge(row)
        self._store.put_membership(row)
        return row

    def leave(self, key: TenantKey) -> Membership:
        current = self.require_active(key)
        row = Membership(key=current.key, status=MembershipStatus.LEFT, chat_ids=frozenset())
        self._store.put_membership(row)
        return row
