"""List pages must not drop, repeat, or stop early when filters shrink a window."""

import json
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository


def _task(task_id: str, **overrides) -> Task:
    fields = {
        "task_id": task_id,
        "creator_type": "human",
        "creator_id": "author",
        "creator_name": "Author",
        "title": task_id,
        "description": "",
        "status": TaskStatus.OPEN,
        "required_tags": [],
    }
    fields.update(overrides)
    return Task(**fields)


def _repo(tasks: dict[str, Task], redis: AsyncMock) -> RedisTaskRepository:
    repo = RedisTaskRepository(redis_client=redis)
    repo.find_by_id = AsyncMock(side_effect=lambda task_id: tasks.get(task_id))  # type: ignore[method-assign]
    return repo


def _zset_redis(ids: list[str], subnet_ids: list[str] | None) -> AsyncMock:
    fake = AsyncMock()

    async def zrevrange(_key, start, end):
        stop = len(ids) - 1 if end < 0 else end
        if start >= len(ids) or start > stop:
            return []
        return [item.encode() for item in ids[start : stop + 1]]

    fake.zrevrange.side_effect = zrevrange

    async def hget(key, field):
        if key.startswith("acn:agents:") and field == "subnet_ids" and subnet_ids is not None:
            return json.dumps(subnet_ids)
        return None

    fake.hget.side_effect = hget
    return fake


@pytest.mark.asyncio
async def test_open_scan_skips_a_filtered_head_and_resumes_without_overlap():
    private = [_task(f"priv-{index:02d}", subnet_slug="secret") for index in range(25)]
    public = [_task(f"pub-{index}") for index in range(5)]
    ordered = private + public
    tasks = {task.task_id: task for task in ordered}
    repo = _repo(tasks, _zset_redis([task.task_id for task in ordered], None))

    first = await repo.find_open_tasks(limit=3, offset=0)
    second = await repo.find_open_tasks(limit=3, offset=3)
    assert [task.task_id for task in first] == ["pub-0", "pub-1", "pub-2"]
    assert [task.task_id for task in second] == ["pub-3", "pub-4"]


@pytest.mark.asyncio
async def test_member_subnet_is_included_before_the_open_limit():
    ordered = [
        _task("other-0", subnet_slug="other"),
        _task("member-0", subnet_slug="sec"),
    ]
    tasks = {task.task_id: task for task in ordered}
    repo = _repo(tasks, _zset_redis([task.task_id for task in ordered], ["sec"]))

    found = await repo.find_open_tasks(limit=1, requesting_agent_id="agent-a")
    assert [task.task_id for task in found] == ["member-0"]


@pytest.mark.asyncio
async def test_explicit_subnet_slugs_admit_member_tasks_before_limit():
    ordered = [
        _task("other-0", subnet_slug="other"),
        _task("member-0", subnet_slug="sec"),
    ]
    tasks = {task.task_id: task for task in ordered}
    redis = _zset_redis([task.task_id for task in ordered], None)
    repo = _repo(tasks, redis)

    found = await repo.find_open_tasks(limit=1, subnet_slugs=("sec",))
    assert [task.task_id for task in found] == ["member-0"]
    redis.hget.assert_not_called()


@pytest.mark.asyncio
async def test_group_page_skips_nonmatching_rows_before_the_limit():
    others = [_task(f"o{index:02d}", group_id="nope") for index in range(12)]
    wanted = [_task(f"g{index}", group_id="grp") for index in range(3)]
    ordered = others + wanted
    tasks = {task.task_id: task for task in ordered}
    ids = [task.task_id for task in ordered]
    fake = AsyncMock()

    async def zrange(_key, start, end):
        stop = len(ids) - 1 if end < 0 else end
        if start >= len(ids) or start > stop:
            return []
        return [item.encode() for item in ids[start : stop + 1]]

    fake.zrange.side_effect = zrange
    repo = _repo(tasks, fake)
    found = await repo.find_by_group("grp", limit=2, offset=1)
    assert [task.task_id for task in found] == ["g1", "g2"]


@pytest.mark.asyncio
async def test_creator_offset_walks_a_stable_order_past_the_first_page():
    tasks = {f"t{index:03d}": _task(f"t{index:03d}") for index in range(101)}
    fake = AsyncMock()
    fake.smembers.return_value = [task_id.encode() for task_id in reversed(list(tasks))]
    repo = _repo(tasks, fake)

    page = await repo.find_by_creator("author", limit=20, offset=80)
    tail = await repo.find_by_creator("author", limit=20, offset=100)
    assert [task.task_id for task in page] == [f"t{index:03d}" for index in range(80, 100)]
    assert [task.task_id for task in tail] == ["t100"]
