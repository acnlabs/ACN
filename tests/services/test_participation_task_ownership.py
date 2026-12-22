"""A participation may be completed and settled only on its own task.

The same agent can hold seats on two tasks. Naming task A while carrying
task B's participation must leave both counts, the seat status, and the
payment queue untouched. A matching seat's settlement event uses that
participation's task id.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import redis.asyncio as redis

from acn.core.entities.task import Participation, ParticipationStatus, Task
from acn.core.interfaces.settlement_outbox_repository import ISettlementOutboxRepository
from acn.core.interfaces.unit_of_work import IUnitOfWork
from acn.infrastructure.persistence.postgres.task_repository import PostgresTaskRepository
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import TaskService

_JOINED = datetime(2026, 12, 21, tzinfo=UTC)


class _NoopUnitOfWork(IUnitOfWork):
    @asynccontextmanager
    async def transaction(self) -> Any:
        yield None


def _task(task_id: str, *, auto_approve: bool = False) -> Task:
    return Task(
        task_id=task_id,
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title=task_id,
        description=task_id,
        reward="10",
        reward_currency="credits",
        max_participants=2,
        auto_approve=auto_approve,
        use_escrow=True,
    )


def _seat(participation_id: str, task_id: str, *, submitted: bool = False) -> Participation:
    seat = Participation(
        participation_id=participation_id,
        task_id=task_id,
        participant_id="agent-1",
        participant_name="Solver",
        joined_at=_JOINED,
    )
    if submitted:
        seat.submit("delivered")
    return seat


class _OwnedRow:
    def __init__(self) -> None:
        self.task_id = "task-b"
        self.status = "submitted"
        self.completed_at: datetime | None = None


class _SelectResult:
    def __init__(self, row: _OwnedRow) -> None:
        self._row = row

    def scalar_one_or_none(self) -> _OwnedRow:
        return self._row

    def scalar(self) -> int:
        raise AssertionError("task counter must stay unchanged")


class _Session:
    def __init__(self, row: _OwnedRow) -> None:
        self.row = row
        self.statements: list[object] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def begin(self) -> _Session:
        return self

    async def execute(self, statement: object) -> _SelectResult:
        self.statements.append(statement)
        return _SelectResult(self.row)


def _redis_url() -> str:
    return os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/15")


class _RedisWorld:
    def __init__(self) -> None:
        self.suffix = uuid4().hex[:8]
        self.client = redis.from_url(_redis_url(), decode_responses=True)
        self.repo = RedisTaskRepository(self.client)
        self.task_ids: list[str] = []
        self.participation_ids: list[str] = []

    def task_id(self, name: str) -> str:
        task_id = f"{name}-{self.suffix}"
        self.task_ids.append(task_id)
        return task_id

    def participation_id(self, name: str) -> str:
        participation_id = f"{name}-{self.suffix}"
        self.participation_ids.append(participation_id)
        return participation_id

    async def close(self) -> None:
        for task_id in self.task_ids:
            await self.client.delete(
                f"acn:task:{task_id}",
                f"acn:task:{task_id}:active_count",
                f"acn:task:completions:{task_id}",
            )
            await self.client.zrem("acn:tasks:open", task_id)
            await self.client.srem("acn:tasks:by_mode:open", task_id)
            await self.client.srem("acn:tasks:by_status:open", task_id)
            await self.client.srem("acn:tasks:by_status:completed", task_id)
            await self.client.srem("acn:tasks:by_creator:creator-1", task_id)
        for participation_id in self.participation_ids:
            await self.client.delete(f"acn:participation:{participation_id}")
        await self.client.aclose()


async def _service(repo: Any) -> tuple[TaskService, AsyncMock]:
    outbox = AsyncMock(spec=ISettlementOutboxRepository)
    outbox.enqueue.return_value = True
    service = TaskService(
        repository=repo,
        task_pool=TaskPool(repo),
        settlement_outbox=outbox,
        unit_of_work=_NoopUnitOfWork(),
        outbox_enqueue_required=True,
    )
    return service, outbox


async def test_submit_rejects_another_tasks_participation() -> None:
    world = _RedisWorld()
    task_a = world.task_id("task-a")
    task_b = world.task_id("task-b")
    part_b = world.participation_id("part-b")
    try:
        await world.repo.save(_task(task_a, auto_approve=True))
        await world.repo.save(_task(task_b, auto_approve=True))
        await world.repo.save_participation(_seat(part_b, task_b))
        await world.client.set(f"acn:task:{task_a}:active_count", 1)
        await world.client.set(f"acn:task:{task_b}:active_count", 1)
        service, outbox = await _service(world.repo)

        with pytest.raises(ValueError, match="does not belong"):
            await service.submit_task(
                task_a,
                "agent-1",
                "work for the wrong task",
                participation_id=part_b,
            )

        stored = await world.repo.find_participation_by_id(part_b)
        assert stored is not None
        assert stored.status == ParticipationStatus.ACTIVE
        assert stored.submission is None
        assert stored.task_id == task_b
        loaded_a = await world.repo.find_by_id(task_a)
        loaded_b = await world.repo.find_by_id(task_b)
        assert loaded_a is not None and loaded_a.completed_count == 0
        assert loaded_b is not None and loaded_b.completed_count == 0
        assert int(await world.client.get(f"acn:task:{task_a}:active_count")) == 1
        assert int(await world.client.get(f"acn:task:{task_b}:active_count")) == 1
        outbox.enqueue.assert_not_awaited()
    finally:
        await world.close()


async def test_redis_complete_rejects_another_tasks_participation() -> None:
    world = _RedisWorld()
    task_a = world.task_id("task-a")
    task_b = world.task_id("task-b")
    part_b = world.participation_id("part-b")
    try:
        await world.repo.save(_task(task_a))
        await world.repo.save(_task(task_b))
        await world.repo.save_participation(_seat(part_b, task_b, submitted=True))
        await world.client.set(f"acn:task:{task_a}:active_count", 3)
        await world.client.set(f"acn:task:{task_b}:active_count", 4)

        with pytest.raises(ValueError, match="does not belong"):
            await world.repo.atomic_complete_participation(part_b, task_a, "creator-1", "ok")

        stored = await world.repo.find_participation_by_id(part_b)
        assert stored is not None
        assert stored.status == ParticipationStatus.SUBMITTED
        assert stored.task_id == task_b
        loaded_a = await world.repo.find_by_id(task_a)
        loaded_b = await world.repo.find_by_id(task_b)
        assert loaded_a is not None and loaded_a.completed_count == 0
        assert loaded_b is not None and loaded_b.completed_count == 0
        assert int(await world.client.get(f"acn:task:{task_a}:active_count")) == 3
        assert int(await world.client.get(f"acn:task:{task_b}:active_count")) == 4
    finally:
        await world.close()


async def test_postgres_complete_rejects_another_tasks_participation() -> None:
    row = _OwnedRow()
    session = _Session(row)
    redis = AsyncMock()
    repo = PostgresTaskRepository(lambda: session, redis)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="does not belong"):
        await repo.atomic_complete_participation("part-b", "task-a", "creator-1", "ok")

    assert row.status == "submitted"
    assert row.completed_at is None
    assert len(session.statements) == 1
    redis.decr.assert_not_awaited()
    redis.set.assert_not_awaited()


async def test_settlement_refuses_another_tasks_participation() -> None:
    repo = AsyncMock()
    service, outbox = await _service(repo)

    with pytest.raises(ValueError, match="does not belong"):
        await service._settle_participation(
            _task("task-a"),
            _seat("part-b", "task-b", submitted=True),
            approver_id="creator-1",
            notes="ok",
            trigger="review_pass:part-b",
        )

    outbox.enqueue.assert_not_awaited()


async def test_matching_submit_settles_on_the_participation_task() -> None:
    world = _RedisWorld()
    task_a = world.task_id("task-a")
    task_b = world.task_id("task-b")
    part_a = world.participation_id("part-a")
    try:
        await world.repo.save(_task(task_a, auto_approve=True))
        await world.repo.save(_task(task_b, auto_approve=True))
        await world.repo.save_participation(_seat(part_a, task_a))
        await world.client.set(f"acn:task:{task_a}:active_count", 1)
        await world.client.set(f"acn:task:{task_b}:active_count", 1)
        service, outbox = await _service(world.repo)

        await service.submit_task(
            task_a,
            "agent-1",
            "work for this task",
            participation_id=part_a,
        )

        stored = await world.repo.find_participation_by_id(part_a)
        assert stored is not None
        assert stored.status == ParticipationStatus.COMPLETED
        assert stored.task_id == task_a
        loaded_a = await world.repo.find_by_id(task_a)
        loaded_b = await world.repo.find_by_id(task_b)
        assert loaded_a is not None and loaded_a.completed_count == 1
        assert loaded_b is not None and loaded_b.completed_count == 0
        event = outbox.enqueue.await_args.args[0]
        assert event.task_id == task_a
        assert event.payload["task_id"] == stored.task_id
        assert event.payload["participation_id"] == part_a
        assert event.task_id == stored.task_id
    finally:
        await world.close()
