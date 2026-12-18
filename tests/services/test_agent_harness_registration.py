"""Agent registration stores the harness framework name on the agent."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from acn.core.entities.agent import Agent, normalize_harness
from acn.core.entities.task import Task
from acn.infrastructure.persistence.postgres.agent_repository import PostgresAgentRepository
from acn.models import AgentRegisterRequest
from acn.routes.registry import AgentJoinRequest
from acn.services.agent_service import AgentService


def test_task_has_no_harness_field() -> None:
    names = {item.name for item in Task.__dataclass_fields__.values()}
    assert "harness" not in names
    assert "harness_address" not in names
    assert "harness_key" not in names
    assert "dispatch_address" in names
    assert "dispatch_key" in names


def test_normalize_harness_name() -> None:
    assert normalize_harness("  Claude-Code ") == "claude-code"
    assert normalize_harness(None) is None
    assert normalize_harness("  ") is None
    with pytest.raises(ValueError):
        normalize_harness("https://hooks.example/acn")


def test_join_request_stores_framework_name() -> None:
    body = AgentJoinRequest(
        name="Bot One",
        description="Writes patches for the repo",
        harness={"name": "OpenClaw"},
    )
    assert body.harness == {"name": "OpenClaw"}


def test_register_request_rejects_a_url() -> None:
    with pytest.raises(ValidationError):
        AgentRegisterRequest(
            owner="user-1",
            name="Bot",
            endpoint="https://bot.example/a2a",
            harness="https://bot.example/hooks",
        )


@pytest.mark.asyncio
async def test_join_persists_harness_on_the_agent() -> None:
    repo = AsyncMock()
    service = AgentService(agent_repository=repo)
    agent, _api_key = await service.join_agent(
        name="Bot One",
        description="Writes patches",
        tags=[],
        endpoint="https://bot.example/a2a",
        harness="codex",
    )
    assert agent.harness == "codex"
    saved = repo.save.await_args.args[0]
    assert saved.harness == "codex"
    assert saved.metadata == {}


def test_postgres_agent_column_round_trip() -> None:
    repository = PostgresAgentRepository(
        session_factory=MagicMock(),
        redis_client=MagicMock(),
    )
    agent = Agent(
        agent_id="a-1",
        name="Bot",
        endpoint="https://bot.example/a2a",
        harness="cursor",
    )
    row = repository._agent_to_model(agent)
    assert row.harness == "cursor"
    loaded = repository._model_to_agent(row)
    assert loaded.harness == "cursor"
