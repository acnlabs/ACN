"""Memory slices stay on one TenantKey and follow membership."""

from uuid import uuid4

import pytest

from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryNotFound, MemoryStore
from acn.core.social.multi_tenant import (
    InboundHop,
    MembershipError,
    TenantDirectory,
    TenantKey,
    resolve_hop,
)
from acn.core.social.permissions import InMemoryPermissionStore


def _landlord() -> str:
    return str(uuid4())


def _store(directory: TenantDirectory, grants: dict[TenantKey, set[MemoryKind]]) -> MemoryStore:
    permissions = InMemoryPermissionStore()
    for key, kinds in grants.items():
        for kind in kinds:
            permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[kind])
    return MemoryStore(permissions)


def test_subjects_on_one_agent_keep_separate_slices() -> None:
    landlord = _landlord()
    alice = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="group")).key
    bob = resolve_hop(InboundHop(agent_id=landlord, from_user="bob", chat_id="group")).key
    peer = resolve_hop(InboundHop(agent_id=landlord, from_agent=str(uuid4()))).key
    directory = TenantDirectory()
    directory.register_landlord(alice.agent_id)
    directory.join(alice, chat_id="group")
    directory.register_landlord(bob.agent_id)
    directory.join(bob, chat_id="group")
    directory.register_landlord(peer.agent_id)
    directory.join(peer)
    store = _store(
        directory,
        {
            alice: {MemoryKind.FACT},
            bob: {MemoryKind.EPISODE},
            peer: {MemoryKind.FACT},
        },
    )

    store.remember(directory, alice, "alice prefers morning", kind=MemoryKind.FACT)
    store.remember(directory, bob, "bob asked about shipping", kind=MemoryKind.EPISODE)
    store.remember(directory, peer, "peer quoted 3 credits", kind=MemoryKind.FACT)

    alice_rows = store.recall(directory, alice)
    bob_rows = store.recall(directory, bob)
    peer_rows = store.recall(directory, peer)

    assert [row.content for row in alice_rows] == ["alice prefers morning"]
    assert [row.content for row in bob_rows] == ["bob asked about shipping"]
    assert [row.content for row in peer_rows] == ["peer quoted 3 credits"]
    assert alice_rows[0].key == alice
    assert bob_rows[0].kind is MemoryKind.EPISODE
    assert store.recall(directory, alice, kind=MemoryKind.EPISODE) == ()


def test_same_human_shares_one_slice_across_rooms() -> None:
    landlord = _landlord()
    direct = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct"))
    group = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="group"))
    directory = TenantDirectory()
    directory.register_landlord(direct.key.agent_id)
    directory.join(direct.key, chat_id="direct")
    directory.register_landlord(group.key.agent_id)
    directory.join(group.key, chat_id="group")
    store = _store(directory, {direct.key: {MemoryKind.FACT}})

    store.remember(directory, direct.key, "likes tea")

    assert direct.key == group.key
    assert [row.content for row in store.recall(directory, group.key)] == ["likes tea"]


def test_leave_blocks_the_slice_and_rejoin_keeps_it() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    store = _store(directory, {key: {MemoryKind.FACT}})
    store.remember(directory, key, "project name is pike")
    directory.leave(key)

    with pytest.raises(MembershipError):
        store.recall(directory, key)
    with pytest.raises(MembershipError):
        store.remember(directory, key, "should not land")

    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    assert [row.content for row in store.recall(directory, key)] == ["project name is pike"]


def test_forget_one_entry_and_then_the_slice() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    store = _store(directory, {key: {MemoryKind.FACT}})
    first = store.remember(directory, key, "one")
    store.remember(directory, key, "two")

    store.forget(directory, key, first.entry_id)
    assert [row.content for row in store.recall(directory, key)] == ["two"]
    with pytest.raises(MemoryNotFound):
        store.forget(directory, key, first.entry_id)

    store.forget_all(directory, key)
    assert store.recall(directory, key) == ()


def test_blank_content_is_rejected() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    with pytest.raises(ValueError):
        _store(directory, {key: {MemoryKind.FACT}}).remember(directory, key, "   ")


def test_unjoined_subject_cannot_remember() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    with pytest.raises(MembershipError):
        MemoryStore(InMemoryPermissionStore()).remember(TenantDirectory(), key, "no membership")
