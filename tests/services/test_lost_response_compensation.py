"""Lost responses must not reverse a write that already landed.

A timeout after create or escrow submit is not proof the write failed.
Refund and rollback run only when a follow-up read confirms the write is absent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.services.task_service import EscrowSubmitFailed, TaskService


def _service(repo: AsyncMock, pool: AsyncMock, escrow: AsyncMock) -> TaskService:
    return TaskService(repository=repo, task_pool=pool, escrow_client=escrow)


def _assigned(**overrides: object) -> Task:
    fields: dict[str, object] = {
        "task_id": "task-lost-submit",
        "creator_type": "human",
        "creator_id": "creator-1",
        "creator_name": "Alice",
        "title": "Lost submit",
        "description": "Lost submit",
        "reward": "10",
        "reward_currency": "credits",
        "max_participants": 1,
        "status": TaskStatus.IN_PROGRESS,
        "assignee_id": "agent-1",
        "assignee_name": "Solver",
        "assignee_type": "agent",
        "assigned_at": datetime(2026, 12, 1, tzinfo=UTC),
        "metadata": {"assignment_id": "asg-1"},
        "use_escrow": True,
    }
    fields.update(overrides)
    return Task(**fields)  # type: ignore[arg-type]


def _escrow_row(status: str) -> EscrowDetailResult:
    return EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status=status,
        assignee_id="agent-1",
    )


async def _create(service: TaskService) -> Task:
    return await service.create_task(
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Lost",
        description="Lost",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        use_escrow=True,
    )


@pytest.mark.asyncio
async def test_create_does_not_refund_when_write_response_is_lost() -> None:
    held: dict[str, Task] = {}
    repo = AsyncMock()
    pool = AsyncMock()
    escrow = AsyncMock()
    escrow.lock_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="locked"
    )

    async def _add(task: Task) -> Task:
        held["task"] = task
        raise TimeoutError("response lost after write")

    async def _find(task_id: str) -> Task | None:
        task = held.get("task")
        if task is not None and task.task_id == task_id:
            return task
        return None

    pool.add.side_effect = _add
    repo.find_by_id.side_effect = _find
    service = _service(repo, pool, escrow)

    created = await _create(service)

    stored = held["task"]
    assert created.task_id == stored.task_id
    assert created.status == TaskStatus.OPEN
    assert created.use_escrow is True
    escrow.refund_v2.assert_not_awaited()
    escrow.lock_v2.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_refunds_only_when_the_row_is_confirmed_absent() -> None:
    repo = AsyncMock()
    repo.find_by_id.return_value = None
    pool = AsyncMock()
    pool.add.side_effect = RuntimeError("int out of range")
    escrow = AsyncMock()
    escrow.lock_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="locked"
    )
    escrow.refund_v2.return_value = EscrowDetailResult(success=True, escrow_id="esc-1")
    service = _service(repo, pool, escrow)

    with pytest.raises(RuntimeError, match="int out of range"):
        await _create(service)

    escrow.refund_v2.assert_awaited_once()
    assert escrow.refund_v2.await_args.args[0] == "esc-1"


@pytest.mark.asyncio
async def test_create_does_not_refund_when_the_row_lookup_fails() -> None:
    repo = AsyncMock()
    repo.find_by_id.side_effect = ConnectionError("database unreachable")
    pool = AsyncMock()
    pool.add.side_effect = TimeoutError("response lost after write")
    escrow = AsyncMock()
    escrow.lock_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="locked"
    )
    service = _service(repo, pool, escrow)

    with pytest.raises(TimeoutError, match="response lost"):
        await _create(service)

    escrow.refund_v2.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_keeps_delivery_when_escrow_response_is_lost() -> None:
    task = _assigned()
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    escrow = AsyncMock()
    escrow.get_by_task.side_effect = [
        _escrow_row("in_progress"),
        _escrow_row("submitted"),
    ]
    escrow.submit_v2.side_effect = TimeoutError("response lost after submit")
    service = _service(repo, AsyncMock(), escrow)

    result = await service.submit_task("task-lost-submit", "agent-1", "draft")

    assert result.status == TaskStatus.SUBMITTED
    assert result.submission == "draft"
    assert repo.compare_and_save.await_count == 1
    escrow.refund_v2.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_keeps_delivery_when_failed_result_hides_a_landed_submit() -> None:
    """The escrow client turns a lost HTTP response into success=False."""
    task = _assigned()
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    escrow = AsyncMock()
    escrow.get_by_task.side_effect = [
        _escrow_row("in_progress"),
        _escrow_row("released"),
    ]
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=False,
        escrow_id="esc-1",
        error="timed out",
    )
    service = _service(repo, AsyncMock(), escrow)

    result = await service.submit_task("task-lost-submit", "agent-1", "draft")

    assert result.status == TaskStatus.SUBMITTED
    assert result.submission == "draft"
    assert repo.compare_and_save.await_count == 1


@pytest.mark.asyncio
async def test_submit_rolls_back_when_escrow_is_confirmed_still_open() -> None:
    task = _assigned()
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    escrow = AsyncMock()
    escrow.get_by_task.return_value = _escrow_row("in_progress")
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=False,
        escrow_id="esc-1",
        status="in_progress",
        error="invalid_transition",
    )
    service = _service(repo, AsyncMock(), escrow)

    with pytest.raises(EscrowSubmitFailed, match="invalid_transition"):
        await service.submit_task("task-lost-submit", "agent-1", "draft")

    assert task.status == TaskStatus.IN_PROGRESS
    assert task.submission is None
    assert repo.compare_and_save.await_count == 2


@pytest.mark.asyncio
async def test_unknown_submit_stays_submitted_and_retry_reconciles() -> None:
    task = _assigned()
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    reads = {"n": 0}

    async def _get(_task_id: str) -> EscrowDetailResult:
        reads["n"] += 1
        if reads["n"] == 1:
            return _escrow_row("in_progress")
        if reads["n"] == 2:
            raise ConnectionError("reread lost")
        return _escrow_row("submitted")

    escrow = AsyncMock()
    escrow.get_by_task.side_effect = _get
    escrow.submit_v2.side_effect = TimeoutError("response lost after submit")
    service = _service(repo, AsyncMock(), escrow)

    with pytest.raises(EscrowSubmitFailed, match="outcome unknown"):
        await service.submit_task("task-lost-submit", "agent-1", "draft")

    assert task.status == TaskStatus.SUBMITTED
    assert task.submission == "draft"
    assert repo.compare_and_save.await_count == 1
    with pytest.raises(ValueError, match="Cannot submit"):
        await service.submit_task("task-lost-submit", "agent-1", "other draft")
    assert task.submission == "draft"

    recovered = await service.submit_task("task-lost-submit", "agent-1", "draft")

    assert recovered.status == TaskStatus.SUBMITTED
    assert recovered.submission == "draft"
    assert escrow.submit_v2.await_count == 1
    assert repo.compare_and_save.await_count == 1
