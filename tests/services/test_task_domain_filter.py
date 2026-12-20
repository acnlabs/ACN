"""Task lists drop anything whose root board this principal cannot see."""

from unittest.mock import AsyncMock

import pytest

from acn.core.entities.board import Board, BoardMember, BoardScope
from acn.core.entities.task import Task
from acn.services.task_service import TaskService


def _task(
    task_id: str,
    *,
    parent: str | None = None,
    board_id: str | None = None,
    subnet_slug: str | None = None,
) -> Task:
    task = Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title=task_id,
        description="task",
        parent_task_id=parent,
        subnet_slug=subnet_slug,
    )
    if board_id:
        task.metadata = {"board_id": board_id}
    return task


def _service(pool: AsyncMock) -> TaskService:
    return TaskService(
        repository=AsyncMock(),
        task_pool=pool,
        payment_manager=None,
        webhook_service=None,
        activity_service=None,
        escrow_client=None,
    )


@pytest.mark.asyncio
async def test_list_tasks_hides_a_task_with_no_board():
    public = Board(board_id="board-public", scope=BoardScope.PUBLIC)
    loose = _task("loose")
    rooted = _task("rooted", board_id=public.board_id)
    pool = AsyncMock()
    pool.get_open_tasks.return_value = [loose, rooted]
    found = await _service(pool).list_tasks(
        principal_id="stranger",
        boards={public.board_id: public},
    )
    assert [task.task_id for task in found] == ["rooted"]


@pytest.mark.asyncio
async def test_list_without_boards_uses_the_task_public_marker():
    public = _task("public")
    boarded = _task("boarded", board_id="board-1")
    subnet = _task("subnet", subnet_slug="acn")
    child = _task("child", parent="public", board_id="board-child")
    pool = AsyncMock()
    pool.get_open_tasks.return_value = [public, boarded, subnet, child]
    found = await _service(pool).list_tasks(principal_id="stranger")
    assert [task.task_id for task in found] == ["public", "child"]
    found = await _service(pool).list_tasks(principal_id="member", subnet_slugs=("acn",))
    assert [task.task_id for task in found] == ["public", "subnet", "child"]


@pytest.mark.asyncio
async def test_get_tasks_for_agent_follows_the_parent_board():
    private = Board(
        board_id="board-private",
        scope=BoardScope.PRIVATE,
        members=(BoardMember("owner"),),
    )
    public = Board(board_id="board-public", scope=BoardScope.PUBLIC)
    root = _task("root", board_id=private.board_id)
    child = _task("child", parent="root", board_id=public.board_id)
    pool = AsyncMock()
    pool.find_tasks_for_agent.return_value = [root, child]
    found = await _service(pool).get_tasks_for_agent(
        ["research"],
        principal_id="stranger",
        boards={private.board_id: private, public.board_id: public},
    )
    assert found == []
    found = await _service(pool).get_tasks_for_agent(
        ["research"],
        principal_id="owner",
        boards={private.board_id: private, public.board_id: public},
    )
    assert [task.task_id for task in found] == ["root", "child"]


@pytest.mark.asyncio
async def test_history_keeps_a_public_task_with_no_board():
    repo = AsyncMock()
    repo.find_by_assignee.return_value = [_task("loose")]
    repo.find_participations_by_user.return_value = []
    repo.find_by_id.return_value = None
    service = _service(AsyncMock())
    service.repository = repo
    history = await service.get_agent_task_history("agent-1")
    assert [item["task_id"] for item in history] == ["loose"]
