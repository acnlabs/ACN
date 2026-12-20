"""create_task checks the parent link before any escrow lock."""

from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task
from acn.core.entities.task_tree import TaskTreeError
from acn.services.task_service import TaskNotFoundException, TaskService


def _task(task_id: str, parent_task_id: str | None) -> Task:
    return Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title=task_id,
        description="task",
        parent_task_id=parent_task_id,
    )


def _service(repo: AsyncMock) -> TaskService:
    return TaskService(
        repository=repo,
        task_pool=AsyncMock(),
        payment_manager=None,
        webhook_service=None,
        activity_service=None,
        escrow_client=None,
    )


@pytest.mark.asyncio
async def test_create_rejects_a_missing_parent():
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    service = _service(repo)
    with pytest.raises(TaskNotFoundException, match="does not exist"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="Child",
            description="A child task",
            reward="0",
            parent_task_id="missing",
        )
    service.task_pool.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_rejects_a_cycle():
    repo = AsyncMock()
    known = {"a": _task("a", "b"), "b": _task("b", "a")}
    repo.find_by_id.side_effect = lambda task_id: known.get(task_id)
    service = _service(repo)
    with pytest.raises(TaskTreeError, match="cycle"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="Again",
            description="Closes the loop",
            reward="0",
            parent_task_id="b",
        )
    service.task_pool.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_backfills_nested_parent_and_rejects_conflict():
    repo = AsyncMock()
    parent = _task("root", None)
    repo.find_by_id.side_effect = lambda task_id: parent if task_id == "root" else None
    repo.save = AsyncMock()
    service = _service(repo)
    service.task_pool.add = AsyncMock()
    created = await service.create_task(
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        reward="0",
        metadata={"parent_task_id": "root"},
    )
    assert created.parent_task_id == "root"
    with pytest.raises(ValueError, match="parent_task_id_conflict"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="Child",
            description="A child task",
            reward="0",
            parent_task_id="root",
            metadata={"extra_metadata": {"parent_task_id": "other"}},
        )
