"""Role definitions belong to one landlord and do not cross agents."""

from uuid import uuid4

import pytest

from acn.core.social.multi_tenant import InboundHop, TenantDirectory, resolve_hop
from acn.core.social.permissions import InMemoryPermissionStore, UnknownRole


def test_same_role_name_stays_inside_each_landlord() -> None:
    landlord_a = str(uuid4())
    landlord_b = str(uuid4())
    key_a = resolve_hop(InboundHop(agent_id=landlord_a, from_user="alice", chat_id="direct")).key
    key_b = resolve_hop(InboundHop(agent_id=landlord_b, from_user="alice", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key_a.agent_id)
    directory.join(key_a, chat_id="direct")
    directory.register_landlord(key_b.agent_id)
    directory.join(key_b, chat_id="direct")
    store = InMemoryPermissionStore()
    store.define_role(landlord_a, "reader", {"recall"})
    store.define_role(landlord_b, "reader", {"invoke"})

    store.grant_role(directory, key_a, "reader")
    store.grant_role(directory, key_b, "reader")

    assert store.check(directory, key_a, "recall") is True
    assert store.check(directory, key_a, "invoke") is False
    assert store.check(directory, key_b, "invoke") is True
    assert store.check(directory, key_b, "recall") is False

    store.define_role(landlord_a, "reader", {"recall", "forget"})
    assert store.check(directory, key_a, "forget") is True
    assert store.check(directory, key_b, "forget") is False
    assert store.check(directory, key_b, "invoke") is True


def test_a_role_defined_on_one_landlord_cannot_be_granted_on_another() -> None:
    landlord_a = str(uuid4())
    landlord_b = str(uuid4())
    key_a = resolve_hop(InboundHop(agent_id=landlord_a, from_user="alice", chat_id="direct")).key
    key_b = resolve_hop(InboundHop(agent_id=landlord_b, from_user="bob", chat_id="direct")).key
    directory = TenantDirectory()
    directory.register_landlord(key_a.agent_id)
    directory.join(key_a, chat_id="direct")
    directory.register_landlord(key_b.agent_id)
    directory.join(key_b, chat_id="direct")
    store = InMemoryPermissionStore()
    store.define_role(landlord_a, "reader", {"recall"})
    store.define_role(landlord_b, "caller", {"invoke"})

    store.grant_role(directory, key_a, "reader")
    with pytest.raises(UnknownRole):
        store.grant_role(directory, key_b, "reader")
    with pytest.raises(UnknownRole):
        store.grant_role(directory, key_a, "caller")

    assert store.check(directory, key_b, "recall") is False
    assert store.check(directory, key_a, "invoke") is False
