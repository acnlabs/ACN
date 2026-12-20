"""Social entry uses the same persistent ledger that join registers.

``remember``, authorization, and check read that ledger. ``join-subject``
is removed.
"""

import sys
from pathlib import Path
from uuid import uuid4

import pytest

from acn.core.entities.agent import Agent
from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryStore
from acn.core.social.multi_tenant import (
    InboundHop,
    MembershipError,
    Subject,
    SubjectKind,
    TenantDirectory,
    TenantKey,
    resolve_hop,
)
from acn.core.social.permissions import InMemoryPermissionStore, PermissionDenied, PermissionStore
from acn.core.social.persistence import (
    SqliteSocialAgentStore,
    network_store,
    network_store_path,
    reset_network_store,
)
from acn.services.agent_service import AgentService

_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "acn" / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import social_entry  # noqa: E402


def test_core_social_exports_memory_and_permissions() -> None:
    from acn.core.social import memory, multi_tenant, permissions, persistence
    from social_agent.permissions.policy import PermissionStore as ShimPolicy
    from social_agent.permissions.store import InMemoryPermissionStore as ShimStore

    assert multi_tenant.TenantDirectory is TenantDirectory
    assert memory.MemoryKind.FACT.value == "fact"
    assert memory.MemoryKind.EPISODE.value == "episode"
    assert permissions.InMemoryPermissionStore is InMemoryPermissionStore
    assert persistence.SqliteSocialAgentStore is SqliteSocialAgentStore
    assert ShimStore is InMemoryPermissionStore
    assert ShimPolicy is PermissionStore


def test_resolve_subject_via_skill() -> None:
    landlord = str(uuid4())
    resolved = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct"))
    assert resolved.key.agent_id == landlord
    assert resolved.key.subject.kind is SubjectKind.HUMAN
    assert resolved.key.subject.id == "alice"
    assert resolved.chat_id == "direct"


async def test_memory_write_via_skill_checks_permission() -> None:
    reset_network_store()
    store = network_store()
    directory = TenantDirectory(store)
    service = AgentService(_Repo())
    service.social = directory
    registered, _api_key = await service.join_agent(
        name="scribe-host",
        description="network only",
        tags=["chat"],
        endpoint="https://example.com/scribe",
    )
    landlord = registered.agent_id
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    assert directory.landlord_registered(landlord) is True
    with pytest.raises(MembershipError):
        social_entry.write_memory(
            agent_id=landlord,
            from_user="alice",
            chat_id="direct",
            content="not a member",
        )
    directory.join(key, chat_id="direct")
    permissions = InMemoryPermissionStore(store)
    with pytest.raises(PermissionDenied):
        social_entry.write_memory(
            agent_id=landlord,
            from_user="alice",
            chat_id="direct",
            content="not yet",
        )
    permissions.define_role(landlord, "scribe", {MEMORY_WRITE_ACTION[MemoryKind.FACT]})
    permissions.grant_role(directory, key, "scribe")
    written = social_entry.write_memory(
        agent_id=landlord,
        from_user="alice",
        chat_id="direct",
        content="kept",
    )
    assert written["content"] == "kept"
    assert written["kind"] == "fact"
    remembered = MemoryStore(permissions, store).recall(directory, key)
    assert [row.content for row in remembered] == ["kept"]
    checked = social_entry.check_action(
        store,
        agent_id=landlord,
        action=MEMORY_WRITE_ACTION[MemoryKind.FACT],
        from_user="alice",
        chat_id="direct",
    )
    assert checked["allowed"] is True
    reopened = SqliteSocialAgentStore(network_store_path())
    try:
        assert reopened.has_landlord(landlord) is True
        assert [row.content for row in reopened.get_memory(key)] == ["kept"]
        grants = reopened.get_grants(key)
        assert grants is not None
        assert "scribe" in grants.roles
    finally:
        reopened.close()
        reset_network_store()


def test_unregistered_join_fails_until_register_landlord() -> None:
    landlord = str(uuid4())
    directory = TenantDirectory()
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    with pytest.raises(MembershipError):
        directory.join(key, chat_id="direct")
    assert directory.register_landlord(landlord) == landlord
    assert directory.register_landlord(landlord) == landlord
    joined = directory.join(key, chat_id="direct")
    assert joined.status.value == "active"
    self_key = TenantKey(agent_id=landlord, subject=Subject.agent(landlord))
    assert directory.get(self_key) is None


class _Repo:
    def __init__(self) -> None:
        self.saved: Agent | None = None

    async def save(self, agent: Agent) -> None:
        self.saved = agent

    async def set_alive(self, agent_id: str, ttl: int) -> None:
        return None


async def test_join_agent_registers_landlord_without_a_subject() -> None:
    bare = AgentService(_Repo())
    assert bare.social is None
    agent, api_key = await bare.join_agent(
        name="bare",
        description="network only",
        tags=["chat"],
        endpoint="https://example.com/agent",
    )
    assert agent.agent_id
    assert api_key

    directory = TenantDirectory()
    service = AgentService(_Repo())
    service.social = directory
    registered, _key = await service.join_agent(
        name="hosted",
        description="network only",
        tags=["chat"],
        endpoint="https://example.com/hosted",
    )
    assert directory.landlord_registered(registered.agent_id) is True
    human = resolve_hop(
        InboundHop(agent_id=registered.agent_id, from_user="alice", chat_id="direct")
    ).key
    assert directory.get(human) is None
    assert directory.register_landlord(registered.agent_id) == registered.agent_id
    assert directory.get(human) is None


async def test_join_registration_survives_store_reopen() -> None:
    store = network_store()
    directory = TenantDirectory(store)
    service = AgentService(_Repo())
    service.social = directory
    registered, _api_key = await service.join_agent(
        name="persist-host",
        description="network only",
        tags=["chat"],
        endpoint="https://example.com/persist",
    )
    reset_network_store()
    reopened = SqliteSocialAgentStore(network_store_path())
    try:
        assert TenantDirectory(reopened).landlord_registered(registered.agent_id) is True
    finally:
        reopened.close()
