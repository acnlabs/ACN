"""Same user under two landlords does not share registry, memory, or grants."""

from uuid import uuid4

import pytest

from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryNotFound, MemoryStore
from acn.core.social.multi_tenant import (
    InboundHop,
    MembershipError,
    MembershipStatus,
    TenantDirectory,
    resolve_hop,
)
from acn.core.social.permissions import InMemoryPermissionStore, PermissionDenied


def test_two_landlords_isolate_the_same_user() -> None:
    user_id = "user-same"
    landlord_a = str(uuid4())
    landlord_b = str(uuid4())
    key_a = resolve_hop(InboundHop(agent_id=landlord_a, from_user=user_id, chat_id="direct")).key
    key_b = resolve_hop(InboundHop(agent_id=landlord_b, from_user=user_id, chat_id="direct")).key

    assert key_a != key_b
    assert key_a.subject.id == key_b.subject.id == user_id
    assert key_a.agent_id != key_b.agent_id

    directory = TenantDirectory()
    directory.register_landlord(key_a.agent_id)
    directory.join(key_a, chat_id="direct")
    assert directory.get(key_b) is None
    with pytest.raises(MembershipError):
        directory.require_active(key_b)

    directory.register_landlord(key_b.agent_id)
    directory.join(key_b, chat_id="direct")
    directory.leave(key_a)
    assert directory.get(key_a).status is MembershipStatus.LEFT
    assert directory.require_active(key_b).status is MembershipStatus.ACTIVE
    directory.register_landlord(key_a.agent_id)
    directory.join(key_a, chat_id="direct")

    memory_permissions = InMemoryPermissionStore()
    memory_permissions.grant_capability(directory, key_a, MEMORY_WRITE_ACTION[MemoryKind.FACT])
    memory = MemoryStore(memory_permissions)
    kept = memory.remember(directory, key_a, "only landlord A")
    assert memory.recall(directory, key_b) == ()
    with pytest.raises(MemoryNotFound):
        memory.forget(directory, key_b, kept.entry_id)
    assert [row.content for row in memory.recall(directory, key_a)] == ["only landlord A"]

    permissions = InMemoryPermissionStore()
    permissions.define_role(landlord_a, "reader", {"recall"})
    permissions.grant_role(directory, key_a, "reader")
    permissions.grant_capability(directory, key_a, "introduce")
    assert permissions.check(directory, key_a, "recall") is True
    assert permissions.check(directory, key_b, "recall") is False
    assert permissions.check(directory, key_b, "introduce") is False
    with pytest.raises(PermissionDenied):
        permissions.require(directory, key_b, "recall")
