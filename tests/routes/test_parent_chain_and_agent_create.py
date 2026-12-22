"""Broken parent chains are 4xx; agent create forwards max_resubmit_attempts."""

from __future__ import annotations

from inspect import unwrap
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from acn.core.entities.task import Task
from acn.core.entities.task_tree import TaskTreeError
from acn.core.errors import ACNHTTPError
from acn.routes import tasks
from acn.services.task_service import TaskNotFoundException, TaskService


@pytest.mark.asyncio
async def test_cycle_and_missing_parent_are_client_errors():
    service = TaskService(repository=AsyncMock(), task_pool=AsyncMock())
    missing = Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="child",
        description="child",
        parent_task_id="gone",
    )
    service.repository.find_by_id.return_value = None
    with pytest.raises((TaskNotFoundException, TaskTreeError)):
        await service.resolve_root_task(missing)

    cycle_a = Task(
        task_id="a",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="a",
        description="a",
        parent_task_id="b",
    )
    cycle_b = Task(
        task_id="b",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="b",
        description="b",
        parent_task_id="a",
    )
    known = {"a": cycle_a, "b": cycle_b}
    service.repository.find_by_id.side_effect = lambda task_id: known.get(task_id)
    with pytest.raises((TaskTreeError, TaskNotFoundException)):
        await service.resolve_root_task(cycle_a)


@pytest.mark.asyncio
async def test_scope_access_maps_broken_parent_to_4xx():
    child = type("T", (), {})()
    child.task_id = "child"
    child.parent_task_id = "gone"
    child.subnet_slug = None
    service = AsyncMock()
    service.resolve_root_task.side_effect = TaskTreeError("parent link would cycle")
    with pytest.raises(ACNHTTPError) as err:
        await tasks._assert_task_scope_access(service, child, "agent-1")
    assert 400 <= err.value.status_code < 500


@pytest.mark.asyncio
async def test_agent_create_forwards_max_resubmit_attempts():
    service = AsyncMock()
    created = Task(
        task_id="t1",
        creator_type="agent",
        creator_id="agent-1",
        creator_name="Agent",
        title="t",
        description="d",
        max_resubmit_attempts=4,
    )
    service.create_task.return_value = created
    service.is_subnet_member.return_value = True
    body = tasks.TaskCreateRequest(
        title="task title",
        description="long enough description",
        reward="0",
        deadline_hours=24,
        max_resubmit_attempts=4,
    )
    await unwrap(tasks.agent_create_task)(
        Request({"type": "http", "headers": []}),
        body,
        agent_info={"agent_id": "agent-1", "name": "Agent"},
        task_service=service,
    )
    assert service.create_task.await_args.kwargs["max_resubmit_attempts"] == 4
