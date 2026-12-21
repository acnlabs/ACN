"""T4: confirm-exit occupies the seat, and submit fails closed on escrow."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis

from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import (
    EscrowClearFailed,
    EscrowSubmitFailed,
    TaskService,
    TaskStatusConflict,
)


def _single(**overrides) -> Task:
    fields = {
        "task_id": "task-single",
        "creator_type": "human",
        "creator_id": "creator-1",
        "creator_name": "Alice",
        "title": "Seat",
        "description": "Seat",
        "reward": "10",
        "reward_currency": "credits",
        "max_participants": 1,
        "status": TaskStatus.IN_PROGRESS,
        "assignee_id": "agent-old",
        "assignee_name": "Old",
        "assignee_type": "agent",
        "assigned_at": datetime(2026, 12, 1, tzinfo=UTC),
        "metadata": {"assignment_id": "asg-old"},
    }
    fields.update(overrides)
    return Task(**fields)


async def _wired() -> tuple[RedisTaskRepository, TaskService]:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/15")
    client = redis.from_url(redis_url, decode_responses=False)
    await client.flushdb()
    repo = RedisTaskRepository(client)
    pool = TaskPool(repo)
    service = TaskService(repository=repo, task_pool=pool)
    return repo, service


def _escrow(*, submit_ok: bool = True, status: str = "in_progress") -> AsyncMock:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status=status,
    )
    escrow.clear_assignee.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="locked",
    )
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=submit_ok,
        escrow_id="esc-1",
        status="submitted" if submit_ok else "in_progress",
        error=None if submit_ok else "invalid_transition",
    )
    return escrow


@pytest.mark.asyncio
async def test_confirm_occupies_exit_before_clearing_escrow() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    await service.offer_seat_release("task-single", "agent-old")
    order: list[str] = []
    escrow = _escrow()

    async def _occupy(*args, **kwargs):
        order.append("occupy")
        return await RedisTaskRepository.occupy_seat_exit(repo, *args, **kwargs)

    async def _clear(*args, **kwargs):
        stored = await repo.find_by_id("task-single")
        assert stored is not None
        assert stored.seat_exit_assignment_id() == "asg-old"
        order.append("clear")
        return escrow.clear_assignee.return_value

    repo.occupy_seat_exit = _occupy  # type: ignore[method-assign]
    escrow.clear_assignee.side_effect = _clear
    service.escrow = escrow
    confirmed = await service.confirm_seat_release("task-single", "creator-1")
    assert order == ["occupy", "clear"]
    assert confirmed.status == TaskStatus.OPEN
    escrow.clear_assignee.assert_awaited()
    assert escrow.clear_assignee.await_args.kwargs["assignment_id"] == "asg-old"


@pytest.mark.asyncio
async def test_submit_is_blocked_while_seat_exit_is_occupied() -> None:
    repo, service = await _wired()
    task = _single(metadata={"assignment_id": "asg-old", "seat_exit_assignment_id": "asg-old"})
    await repo.save(task)
    with pytest.raises(TaskStatusConflict, match="seat_exit"):
        await service.submit_task("task-single", "agent-old", "done")
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.status == TaskStatus.IN_PROGRESS
    assert stored.submitted_at is None


@pytest.mark.asyncio
async def test_submit_rolls_back_when_escrow_submit_fails() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    service.escrow = _escrow(submit_ok=False)
    with pytest.raises(EscrowSubmitFailed, match="invalid_transition"):
        await service.submit_task("task-single", "agent-old", "done")
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.status == TaskStatus.IN_PROGRESS
    assert stored.submitted_at is None
    assert stored.submission is None


@pytest.mark.asyncio
async def test_confirm_aborts_reopen_when_escrow_clear_fails() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    await service.offer_seat_release("task-single", "agent-old")
    escrow = _escrow()
    escrow.clear_assignee.return_value = EscrowDetailResult(
        success=False,
        escrow_id="esc-1",
        status="in_progress",
        assignee_id="agent-old",
        error="invalid_transition",
    )
    service.escrow = escrow
    with pytest.raises(EscrowClearFailed, match="invalid_transition"):
        await service.confirm_seat_release("task-single", "creator-1")
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.status == TaskStatus.IN_PROGRESS
    assert stored.assignee_id == "agent-old"
    assert stored.live_assignment_id() == "asg-old"
