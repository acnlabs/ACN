"""Replacing the item list leaves the rest of the task metadata alone."""

from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task
from acn.services.task_service import TaskService


def _task(**overrides) -> Task:
    defaults = {
        "task_id": "task-001",
        "creator_type": "human",
        "creator_id": "creator-001",
        "creator_name": "Alice",
        "title": "Checklist",
        "description": "Items only",
        "reward": "0",
        "metadata": {
            "escrow_config": {"pool": False},
            "items": [
                {
                    "id": "it_1",
                    "title": "old",
                    "method": "operation",
                    "required": True,
                    "waits_for": [],
                }
            ],
        },
    }
    defaults.update(overrides)
    return Task(**defaults)


def _service(task: Task, won: bool = True) -> tuple[TaskService, AsyncMock]:
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = won
    return TaskService(repository=repo), repo


@pytest.mark.asyncio
async def test_creator_replaces_items_and_keeps_other_metadata():
    task = _task()
    service, repo = _service(task)
    updated = await service.replace_task_items(
        "task-001",
        "creator-001",
        [
            {"id": "it_1", "title": "new", "method": "operation"},
            {"id": "it_2", "title": "hand in", "method": "deliverable", "waits_for": ["it_1"]},
        ],
    )
    assert updated.metadata["escrow_config"] == {"pool": False}
    assert [row["title"] for row in updated.metadata["items"]] == ["new", "hand in"]
    assert "reward" not in updated.metadata["items"][0]
    repo.compare_and_save.assert_awaited()


@pytest.mark.asyncio
async def test_stranger_org_and_money_cannot_rewrite_the_list():
    task = _task()
    service, repo = _service(task)
    with pytest.raises(PermissionError):
        await service.replace_task_items("task-001", "someone-else", [])
    org = _task(creator_type="org", creator_id="org-1")
    org_service, org_repo = _service(org)
    with pytest.raises(PermissionError):
        await org_service.replace_task_items("task-001", "org-1", [])
    with pytest.raises(ValueError, match="amount or deadline"):
        await service.replace_task_items(
            "task-001",
            "creator-001",
            [{"id": "it_1", "title": "paid", "method": "operation", "reward": "5"}],
        )
    repo.compare_and_save.assert_not_awaited()
    org_repo.compare_and_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_creator_renames_an_open_task_without_touching_metadata():
    from acn.core.entities.task import TaskStatus

    task = _task()
    service, repo = _service(task)
    updated = await service.rename_task("task-001", "creator-001", "  Renamed checklist  ")
    assert updated.title == "Renamed checklist"
    assert updated.metadata["escrow_config"] == {"pool": False}
    assert updated.metadata["items"][0]["title"] == "old"
    repo.compare_and_save.assert_awaited()

    busy = _task(status=TaskStatus.IN_PROGRESS)
    busy_service, busy_repo = _service(busy)
    with pytest.raises(ValueError, match="no longer be renamed"):
        await busy_service.rename_task("task-001", "creator-001", "Too late now")
    with pytest.raises(PermissionError):
        await service.rename_task("task-001", "someone-else", "Not yours")
    busy_repo.compare_and_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_list_drops_items_without_touching_escrow():
    task = _task()
    service, _repo = _service(task)
    updated = await service.replace_task_items("task-001", "creator-001", [])
    assert "items" not in updated.metadata
    assert updated.metadata["escrow_config"] == {"pool": False}
