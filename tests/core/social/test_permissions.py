"""Permission grants stay on one TenantKey and follow membership."""

from uuid import uuid4

import pytest

from acn.core.social.multi_tenant import InboundHop, MembershipError, TenantDirectory, resolve_hop
from acn.core.social.permissions import (
    InMemoryPermissionStore,
    PermissionDenied,
    PermissionNotHeld,
    PermissionStore,
    UnknownRole,
)


def _landlord() -> str:
    return str(uuid4())


def test_store_matches_the_swappable_protocol() -> None:
    assert isinstance(InMemoryPermissionStore(), PermissionStore)


def test_subjects_on_one_agent_keep_separate_grants() -> None:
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
    store = InMemoryPermissionStore()
    store.define_role(landlord, "reader", frozenset({"recall"}))
    store.define_role(landlord, "caller", frozenset({"invoke"}))

    store.grant_role(directory, alice, "reader")
    store.grant_capability(directory, alice, "introduce")
    store.grant_role(directory, peer, "caller")

    assert store.check(directory, alice, "recall") is True
    assert store.check(directory, alice, "introduce") is True
    assert store.check(directory, alice, "invoke") is False
    assert store.check(directory, bob, "recall") is False
    assert store.check(directory, peer, "invoke") is True
    assert store.check(directory, peer, "recall") is False
    store.require(directory, alice, "recall")
    with pytest.raises(PermissionDenied):
        store.require(directory, bob, "recall")


def test_same_human_shares_grants_across_rooms() -> None:
    landlord = _landlord()
    direct = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct"))
    group = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="group"))
    directory = TenantDirectory()
    directory.register_landlord(direct.key.agent_id)
    directory.join(direct.key, chat_id="direct")
    directory.register_landlord(group.key.agent_id)
    directory.join(group.key, chat_id="group")
    store = InMemoryPermissionStore()
    store.define_role(landlord, "reader", ("recall",))

    store.grant_role(directory, direct.key, "reader")

    assert direct.key == group.key
    assert store.check(directory, group.key, "recall") is True


def test_role_change_applies_to_subjects_who_hold_the_name() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    store = InMemoryPermissionStore()
    store.define_role(landlord, "reader", {"recall"})
    store.grant_role(directory, key, "reader")
    store.define_role(landlord, "reader", {"recall", "forget"})

    assert store.check(directory, key, "forget") is True


def test_leave_denies_checks_and_rejoin_keeps_grants() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    store = InMemoryPermissionStore()
    store.grant_capability(directory, key, "recall")
    directory.leave(key)

    with pytest.raises(MembershipError):
        store.check(directory, key, "recall")
    with pytest.raises(MembershipError):
        store.grant_capability(directory, key, "forget")

    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    assert store.check(directory, key, "recall") is True


def test_revoke_and_unknown_names() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    store = InMemoryPermissionStore()
    store.define_role(landlord, "reader", {"recall"})
    store.grant_role(directory, key, "reader")
    store.grant_capability(directory, key, "introduce")

    store.revoke_capability(directory, key, "introduce")
    store.revoke_role(directory, key, "reader")
    assert store.check(directory, key, "recall") is False
    assert store.check(directory, key, "introduce") is False
    with pytest.raises(PermissionNotHeld):
        store.revoke_role(directory, key, "reader")
    with pytest.raises(UnknownRole):
        store.grant_role(directory, key, "missing")
    with pytest.raises(ValueError):
        store.check(directory, key, "  ")


def test_unjoined_subject_cannot_be_granted() -> None:
    landlord = _landlord()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    with pytest.raises(MembershipError):
        InMemoryPermissionStore().grant_capability(TenantDirectory(), key, "recall")
