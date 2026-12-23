"""Gateway directory projection and business-store sync."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from acn.core.entities import Agent, Subnet
from acn.infrastructure.messaging.subnet_manager import SubnetManager
from acn.models import SubnetInfo
from acn.services.subnet_directory import (
    gateway_a2a_url,
    gateway_ws_url,
    subnet_entity_to_gateway_info,
)
from acn.services.subnet_service import SubnetService


def _subnet(**overrides) -> Subnet:
    data = {
        "slug": "team-a",
        "name": "Team A",
        "owner": "agent-owner",
        "created_at": datetime.now(UTC),
        "member_agent_ids": {"agent-owner"},
    }
    data.update(overrides)
    return Subnet(**data)


def test_gateway_urls_use_registered_paths():
    base = "https://api.example.dev"
    assert gateway_ws_url(base, "team-a") == (
        "https://api.example.dev/gateway/connect/team-a/{agent_id}"
    )
    assert gateway_a2a_url(base, "team-a") == (
        "https://api.example.dev/gateway/a2a/team-a/{agent_id}"
    )


def test_entity_to_gateway_info_maps_security_config():
    subnet = _subnet(
        is_private=True,
        join_policy="approval",
        security_config={"bearer": {"type": "http", "scheme": "bearer"}},
    )
    info = subnet_entity_to_gateway_info(subnet)
    assert info.slug == "team-a"
    assert info.security_schemes is not None
    assert info.security_schemes["bearer"].type == "http"
    assert info.security_schemes["bearer"].scheme == "bearer"


def test_entity_to_gateway_info_public_has_no_schemes():
    info = subnet_entity_to_gateway_info(_subnet())
    assert info.security_schemes is None


def _manager() -> SubnetManager:
    return SubnetManager(
        agent_service=MagicMock(),
        redis_client=AsyncMock(),
        gateway_base_url="https://api.example.dev",
    )


def test_upsert_and_drop_keep_gateway_directory_in_sync():
    manager = _manager()
    info = SubnetInfo(slug="team-a", name="Team A", owner="agent-owner")
    manager.upsert_business_subnet(info)
    assert manager.subnet_exists("team-a")

    refreshed = SubnetInfo(slug="team-a", name="Team A2", owner="agent-owner")
    manager.upsert_business_subnet(refreshed)
    stored = manager.get_subnet("team-a")
    assert stored is not None
    assert stored.name == "Team A2"


@pytest.mark.asyncio
async def test_drop_business_subnet_removes_runtime_entry():
    manager = _manager()
    manager.upsert_business_subnet(
        SubnetInfo(slug="team-a", name="Team A", owner="agent-owner")
    )
    await manager.drop_business_subnet("team-a")
    assert not manager.subnet_exists("team-a")
    await manager.drop_business_subnet("public")
    assert manager.subnet_exists("public")


@pytest.mark.asyncio
async def test_create_and_delete_sync_attached_gateway_directory():
    repo = AsyncMock()
    repo.exists.return_value = False
    repo.find_by_id.return_value = None
    repo.find_by_parent.return_value = []
    repo.delete.return_value = True

    manager = _manager()
    service = SubnetService(repo)
    service.attach_gateway_directory(manager)

    created = await service.create_subnet(
        slug="team-a",
        name="Team A",
        owner="agent-owner",
        security_config={"bearer": {"type": "http", "scheme": "bearer"}},
        is_private=True,
        join_policy="approval",
    )
    assert manager.subnet_exists("team-a")
    gateway_info = manager.get_subnet("team-a")
    assert gateway_info is not None
    assert gateway_info.security_schemes is not None
    assert not manager.is_subnet_public("team-a")

    repo.find_by_id.return_value = created
    deleted = await service.delete_subnet("team-a", "agent-owner")
    assert deleted is True
    assert not manager.subnet_exists("team-a")


@pytest.mark.asyncio
async def test_add_member_writes_agent_reverse_list():
    subnet = _subnet(member_agent_ids={"agent-owner"})
    repo = AsyncMock()
    repo.find_by_id.return_value = subnet

    agent = Agent(
        agent_id="agent-bob",
        name="Bob",
        endpoint="https://example.dev/bob",
        subnet_ids=["public"],
    )
    agent_repo = AsyncMock()
    agent_repo.find_by_id.return_value = agent

    service = SubnetService(repo, agent_repository=agent_repo)
    await service.add_member("team-a", "agent-bob")

    assert "agent-bob" in subnet.member_agent_ids
    assert "team-a" in agent.subnet_ids
    agent_repo.save.assert_awaited()


@pytest.mark.asyncio
async def test_approve_join_request_writes_agent_reverse_list():
    from acn.core.entities import SubnetJoinRequest
    from acn.core.interfaces import ISubnetJoinRequestRepository

    subnet = _subnet(
        join_policy="approval",
        is_private=True,
        member_agent_ids={"alice"},
        owner="alice",
    )
    repo = AsyncMock()
    repo.find_by_id.return_value = subnet

    pending = SubnetJoinRequest(
        request_id="rq-1",
        slug="team-a",
        agent_id="bob",
        kind="join_request",
        status="pending",
        initiated_by="bob",
    )
    join_repo = AsyncMock(spec=ISubnetJoinRequestRepository)
    join_repo.find_by_id.return_value = pending

    agent = Agent(
        agent_id="bob",
        name="Bob",
        endpoint="https://example.dev/bob",
        subnet_ids=["public"],
    )
    agent_repo = AsyncMock()
    agent_repo.find_by_id.return_value = agent

    service = SubnetService(
        repo,
        agent_repository=agent_repo,
        subnet_join_request_repository=join_repo,
    )
    await service.approve_join_request("team-a", "rq-1", owner_id="alice")

    assert "bob" in subnet.member_agent_ids
    assert "team-a" in agent.subnet_ids
