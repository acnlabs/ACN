"""Child tasks inherit root scope; lists page by scanned position."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.services.task_service import TaskService


def _task(
    task_id: str,
    *,
    parent: str | None = None,
    subnet_slug: str | None = None,
    board_id: str | None = None,
) -> Task:
    task = Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title=task_id,
        description=task_id,
        parent_task_id=parent,
        subnet_slug=subnet_slug,
        status=TaskStatus.OPEN,
    )
    if board_id:
        task.metadata = {"board_id": board_id}
    return task


def _service(repo: AsyncMock, pool: AsyncMock | None = None) -> TaskService:
    return TaskService(
        repository=repo,
        task_pool=pool or AsyncMock(),
        payment_manager=None,
        webhook_service=None,
        activity_service=None,
        escrow_client=None,
    )


@pytest.mark.asyncio
async def test_child_create_inherits_private_board_root_scope():
    root = _task("root", subnet_slug="board:priv", board_id="priv")
    repo = AsyncMock()
    repo.find_by_id.side_effect = lambda task_id: root if task_id == "root" else None
    pool = AsyncMock()
    service = _service(repo, pool)
    created = await service.create_task(
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="child",
        description="child",
        parent_task_id="root",
    )
    assert created.subnet_slug == "board:priv"
    assert created.metadata.get("board_id") == "priv"
    pool.add.assert_awaited()


@pytest.mark.asyncio
async def test_child_create_inherits_ordinary_subnet_scope():
    root = _task("root", subnet_slug="acn-lab")
    repo = AsyncMock()
    repo.find_by_id.side_effect = lambda task_id: root if task_id == "root" else None
    service = _service(repo)
    created = await service.create_task(
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="child",
        description="child",
        parent_task_id="root",
    )
    assert created.subnet_slug == "acn-lab"


@pytest.mark.asyncio
async def test_match_and_history_keep_public_tasks_without_boards():
    public = _task("public")
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    repo.find_by_assignee.return_value = [public]
    repo.find_participations_by_user.return_value = []
    pool = AsyncMock()
    pool.find_tasks_for_agent.return_value = [public]
    service = _service(repo, pool)
    matched = await service.get_tasks_for_agent(["python"], principal_id="agent-1")
    assert [task.task_id for task in matched] == ["public"]
    history = await service.get_agent_task_history("agent-1")
    assert [item["task_id"] for item in history] == ["public"]


@pytest.mark.asyncio
async def test_list_page_scans_past_hidden_rows_and_advances_by_scan():
    hidden = [
        _task(f"priv-{index}", subnet_slug="board:priv", board_id="priv")
        for index in range(3)
    ]
    visible = [_task("pub-a"), _task("pub-b")]
    pool = AsyncMock()

    async def _open(*, mode, tags, limit, offset, requesting_agent_id):
        rows = hidden + visible
        return rows[offset : offset + limit]

    pool.get_open_tasks.side_effect = _open
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    service = _service(repo, pool)
    page, has_more, next_offset = await service.list_visible_page(
        limit=2,
        offset=0,
        requesting_agent_id="stranger",
    )
    assert [task.task_id for task in page] == ["pub-a", "pub-b"]
    assert next_offset == 5
    assert has_more is False

    first, more, cursor = await service.list_visible_page(
        limit=1,
        offset=0,
        requesting_agent_id="stranger",
    )
    assert [task.task_id for task in first] == ["pub-a"]
    assert cursor == 4
    assert more is True
    second, _, cursor2 = await service.list_visible_page(
        limit=1,
        offset=cursor,
        requesting_agent_id="stranger",
    )
    assert [task.task_id for task in second] == ["pub-b"]
    assert cursor2 == 5


@pytest.mark.asyncio
async def test_paging_has_no_duplicates_or_early_end():
    hidden = [
        _task(f"priv-{index}", subnet_slug="board:priv", board_id="priv")
        for index in range(4)
    ]
    visible = [_task(f"pub-{index}") for index in range(5)]
    rows = hidden[:2] + visible[:2] + hidden[2:] + visible[2:]
    pool = AsyncMock()

    async def _open(*, mode, tags, limit, offset, requesting_agent_id):
        return rows[offset : offset + limit]

    pool.get_open_tasks.side_effect = _open
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    service = _service(repo, pool)
    seen: list[str] = []
    offset = 0
    pages = 0
    while True:
        page, has_more, next_offset = await service.list_visible_page(
            limit=2,
            offset=offset,
            requesting_agent_id="stranger",
        )
        ids = [task.task_id for task in page]
        assert ids
        assert not set(ids) & set(seen)
        seen.extend(ids)
        pages += 1
        if not has_more:
            break
        assert next_offset > offset
        offset = next_offset
        assert pages < 10
    assert seen == [f"pub-{index}" for index in range(5)]
    assert pages >= 3



@pytest.mark.asyncio
async def test_creator_pages_reach_every_task_without_memory_cap():
    """Author queries used to fetch at most limit*4 rows and stop."""
    rows = [_task(f"t{index:03d}") for index in range(101)]
    calls: list[tuple[int, int]] = []

    async def _by_creator(creator_id, limit=50, offset=0):
        assert creator_id == "author"
        calls.append((limit, offset))
        return rows[offset : offset + limit]

    repo = AsyncMock()
    repo.find_by_id.return_value = None
    repo.find_by_creator.side_effect = _by_creator
    service = _service(repo)
    seen: list[str] = []
    offset = 0
    while True:
        page, has_more, next_offset = await service.list_visible_page(
            limit=20,
            offset=offset,
            creator_id="author",
        )
        ids = [task.task_id for task in page]
        assert ids
        assert not set(ids) & set(seen)
        seen.extend(ids)
        if not has_more:
            break
        assert next_offset > offset
        offset = next_offset
        assert offset < 500
    assert seen == [task.task_id for task in rows]
    assert calls
    assert all(limit <= 20 for limit, _offset in calls)
    assert calls[-1][1] >= 100


@pytest.mark.asyncio
async def test_match_passes_member_subnets_before_the_candidate_limit():
    subnet_task = _task("in-subnet", subnet_slug="sec")
    pool = AsyncMock()
    pool.find_tasks_for_agent.return_value = [subnet_task]
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    service = _service(repo, pool)
    agent_repo = AsyncMock()
    agent_repo.find_by_id.return_value = type("Agent", (), {"subnet_ids": ["sec"]})()
    service.agent_repository = agent_repo

    found = await service.get_tasks_for_agent(
        ["python"],
        limit=1,
        principal_id="agent-1",
    )
    assert [task.task_id for task in found] == ["in-subnet"]
    kwargs = pool.find_tasks_for_agent.await_args.kwargs
    assert kwargs.get("requesting_agent_id") == "agent-1"
    assert tuple(kwargs.get("subnet_slugs") or ()) == ("sec",)
    assert kwargs.get("limit") == 1 or pool.find_tasks_for_agent.await_args.args[-1:] == (1,)
