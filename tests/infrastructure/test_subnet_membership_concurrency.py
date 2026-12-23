"""Concurrent subnet membership must not lose joins or leaves.

``add_member`` used to read the subnet, mutate ``member_agent_ids``
in memory, and write the whole list back through ``save``. Two
overlapping joins could each persist a snapshot that omitted the
other agent. These tests drive the real Redis / Postgres
repositories through ``SubnetService`` and assert both members
survive, and that ``agent.subnet_ids`` stays aligned.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime

import pytest
import redis.asyncio as redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from acn.core.entities import Agent, Subnet
from acn.infrastructure.persistence.postgres.agent_repository import (
    PostgresAgentRepository,
)
from acn.infrastructure.persistence.postgres.models import AgentModel, SubnetModel
from acn.infrastructure.persistence.postgres.subnet_repository import (
    PostgresSubnetRepository,
)
from acn.infrastructure.persistence.redis.agent_repository import (
    RedisAgentRepository,
)
from acn.infrastructure.persistence.redis.subnet_repository import (
    RedisSubnetRepository,
)
from acn.services.subnet_service import SubnetService


def _slug() -> str:
    return f"cas-mem-{uuid.uuid4().hex[:12]}"


def _subnet(slug: str, members: set[str]) -> Subnet:
    return Subnet(
        slug=slug,
        name="concurrency",
        owner="owner",
        created_at=datetime.now(UTC),
        member_agent_ids=set(members),
    )


def _agent(agent_id: str) -> Agent:
    return Agent(
        agent_id=agent_id,
        name=agent_id,
        endpoint=f"https://example.dev/{agent_id}",
        subnet_ids=["public"],
    )


async def _seed_agents(agent_repo, agent_ids: list[str]) -> None:
    for agent_id in agent_ids:
        await agent_repo.save(_agent(agent_id))


async def _assert_reverse(
    agent_repo, agent_ids: list[str], slug: str, *, present: bool
) -> None:
    for agent_id in agent_ids:
        agent = await agent_repo.find_by_id(agent_id)
        assert agent is not None
        if present:
            assert slug in agent.subnet_ids
        else:
            assert slug not in agent.subnet_ids


@pytest.fixture
async def redis_client():
    url = os.environ.get("REDIS_URL", "redis://localhost:6379/15")
    client = redis.from_url(url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 — skip when Redis is down
        await client.aclose()
        pytest.skip(f"Redis unavailable: {exc}")
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_redis_concurrent_adds_keep_both_members(redis_client):
    subnet_repo = RedisSubnetRepository(redis_client)
    agent_repo = RedisAgentRepository(redis_client)
    service = SubnetService(subnet_repo, agent_repository=agent_repo)
    slug = _slug()
    await subnet_repo.save(_subnet(slug, {"owner"}))
    await _seed_agents(agent_repo, ["alice", "bob"])
    try:
        await asyncio.gather(
            service.add_member(slug, "alice"),
            service.add_member(slug, "bob"),
        )
        loaded = await subnet_repo.find_by_id(slug)
        assert loaded is not None
        assert {"owner", "alice", "bob"} <= loaded.member_agent_ids
        await _assert_reverse(agent_repo, ["alice", "bob"], slug, present=True)
    finally:
        await subnet_repo.delete(slug)
        await agent_repo.delete("alice")
        await agent_repo.delete("bob")


@pytest.mark.asyncio
async def test_redis_concurrent_add_and_remove_do_not_clobber(redis_client):
    subnet_repo = RedisSubnetRepository(redis_client)
    agent_repo = RedisAgentRepository(redis_client)
    service = SubnetService(subnet_repo, agent_repository=agent_repo)
    slug = _slug()
    await subnet_repo.save(_subnet(slug, {"owner", "alice", "bob"}))
    await _seed_agents(agent_repo, ["alice", "bob", "carol"])
    for agent_id in ("alice", "bob"):
        agent = await agent_repo.find_by_id(agent_id)
        assert agent is not None
        agent.add_to_subnet(slug)
        await agent_repo.save(agent)
    try:
        await asyncio.gather(
            service.add_member(slug, "carol"),
            service.remove_member(slug, "alice"),
        )
        loaded = await subnet_repo.find_by_id(slug)
        assert loaded is not None
        assert "carol" in loaded.member_agent_ids
        assert "bob" in loaded.member_agent_ids
        assert "owner" in loaded.member_agent_ids
        assert "alice" not in loaded.member_agent_ids
        await _assert_reverse(agent_repo, ["carol", "bob"], slug, present=True)
        await _assert_reverse(agent_repo, ["alice"], slug, present=False)
    finally:
        await subnet_repo.delete(slug)
        for agent_id in ("alice", "bob", "carol"):
            await agent_repo.delete(agent_id)


@pytest.mark.asyncio
async def test_redis_repeated_concurrent_joins_never_drop_a_member(
    redis_client,
):
    subnet_repo = RedisSubnetRepository(redis_client)
    service = SubnetService(subnet_repo)
    lost = 0
    rounds = 20
    slugs: list[str] = []
    try:
        for _ in range(rounds):
            slug = _slug()
            slugs.append(slug)
            await subnet_repo.save(_subnet(slug, {"owner"}))
            await asyncio.gather(
                service.add_member(slug, "alice"),
                service.add_member(slug, "bob"),
            )
            loaded = await subnet_repo.find_by_id(slug)
            members = loaded.member_agent_ids if loaded else set()
            if not {"alice", "bob"} <= members:
                lost += 1
        assert lost == 0
    finally:
        for slug in slugs:
            await subnet_repo.delete(slug)


pg_url = os.environ.get("ACN_INTEGRATION_PG_URL")


@pytest.fixture
async def pg_factory():
    if not pg_url:
        pytest.skip("needs ACN_INTEGRATION_PG_URL")
    engine = create_async_engine(pg_url, future=True, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.run_sync(SubnetModel.__table__.drop, checkfirst=True)
        await conn.run_sync(AgentModel.__table__.drop, checkfirst=True)
        await conn.run_sync(SubnetModel.__table__.create, checkfirst=True)
        await conn.run_sync(AgentModel.__table__.create, checkfirst=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pg_concurrent_adds_keep_both_members(pg_factory, redis_client):
    subnet_repo = PostgresSubnetRepository(pg_factory)
    agent_repo = PostgresAgentRepository(pg_factory, redis_client)
    service = SubnetService(subnet_repo, agent_repository=agent_repo)
    slug = _slug()
    await subnet_repo.save(_subnet(slug, {"owner"}))
    await _seed_agents(agent_repo, ["alice", "bob"])

    await asyncio.gather(
        service.add_member(slug, "alice"),
        service.add_member(slug, "bob"),
    )
    loaded = await subnet_repo.find_by_id(slug)
    assert loaded is not None
    assert {"owner", "alice", "bob"} <= loaded.member_agent_ids
    await _assert_reverse(agent_repo, ["alice", "bob"], slug, present=True)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pg_concurrent_add_and_remove_do_not_clobber(
    pg_factory, redis_client
):
    subnet_repo = PostgresSubnetRepository(pg_factory)
    agent_repo = PostgresAgentRepository(pg_factory, redis_client)
    service = SubnetService(subnet_repo, agent_repository=agent_repo)
    slug = _slug()
    await subnet_repo.save(_subnet(slug, {"owner", "alice", "bob"}))
    await _seed_agents(agent_repo, ["alice", "bob", "carol"])
    for agent_id in ("alice", "bob"):
        await agent_repo.add_subnet_id(agent_id, slug)

    await asyncio.gather(
        service.add_member(slug, "carol"),
        service.remove_member(slug, "alice"),
    )
    loaded = await subnet_repo.find_by_id(slug)
    assert loaded is not None
    assert "carol" in loaded.member_agent_ids
    assert "bob" in loaded.member_agent_ids
    assert "owner" in loaded.member_agent_ids
    assert "alice" not in loaded.member_agent_ids
    await _assert_reverse(agent_repo, ["carol", "bob"], slug, present=True)
    await _assert_reverse(agent_repo, ["alice"], slug, present=False)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pg_stale_save_does_not_drop_concurrent_member(pg_factory):
    repo = PostgresSubnetRepository(pg_factory)
    slug = _slug()
    await repo.save(_subnet(slug, {"owner"}))
    stale = await repo.find_by_id(slug)
    assert stale is not None
    await repo.add_member(slug, "alice")
    stale.name = "renamed"
    await repo.save(stale)
    loaded = await repo.find_by_id(slug)
    assert loaded is not None
    assert loaded.name == "renamed"
    assert "alice" in loaded.member_agent_ids
