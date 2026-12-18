"""Writes require the capability for that memory kind. Reads do not."""

from uuid import uuid4

import pytest

from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryStore
from acn.core.social.multi_tenant import InboundHop, MembershipError, TenantDirectory, resolve_hop
from acn.core.social.permissions import InMemoryPermissionStore, PermissionDenied


def _key():
    landlord = str(uuid4())
    return resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key


def test_granted_subject_can_write_that_kind() -> None:
    key = _key()
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    permissions = InMemoryPermissionStore()
    permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[MemoryKind.FACT])
    permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[MemoryKind.EPISODE])
    store = MemoryStore(permissions)

    store.remember(directory, key, "stable fact", kind=MemoryKind.FACT)
    store.remember(directory, key, "one event", kind=MemoryKind.EPISODE)

    assert [row.content for row in store.recall(directory, key)] == ["stable fact", "one event"]


def test_write_without_that_grant_is_denied() -> None:
    key = _key()
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    permissions = InMemoryPermissionStore()
    permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[MemoryKind.FACT])
    store = MemoryStore(permissions)

    store.remember(directory, key, "allowed fact")
    with pytest.raises(PermissionDenied) as denied:
        store.remember(directory, key, "not granted", kind=MemoryKind.EPISODE)

    assert denied.value.action == MEMORY_WRITE_ACTION[MemoryKind.EPISODE]
    assert [row.content for row in store.recall(directory, key)] == ["allowed fact"]


def test_inactive_subject_cannot_write_even_with_the_grant() -> None:
    key = _key()
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    permissions = InMemoryPermissionStore()
    permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[MemoryKind.FACT])
    store = MemoryStore(permissions)
    store.remember(directory, key, "kept")
    directory.leave(key)

    with pytest.raises(MembershipError):
        store.remember(directory, key, "should not land")

    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    assert [row.content for row in store.recall(directory, key)] == ["kept"]
