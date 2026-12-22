"""Lost responses must not reverse a write that already landed."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.services.task_service import TaskService


def _open_task() -> Task:
    return Task(
        task_id="task-lost",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Lost",
        description="Lost",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.OPEN,
        use_escrow=True,
        total_budget="10",
    )


def _assigned() -> Task:
    return Task(
        task_id="task-lost-submit",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Lost submit",
        description="Lost submit",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        assignee_name="Solver",
        assignee_type="agent",
        assigned_at=datetime(2026, 12, 1, tzinfo=UTC),
        metadata={"assignment_id": "asg-1"},
        use_escrow=True,
    )


@pytest.mark.asyncio
async def test_create_does_not_refund_when_task_row_already_exists() -> None:
    stored = _open_task()
    repo = AsyncMock()
    repo.find_by_id.return_value = stored
    pool = AsyncMock()
    pool.add.side_effect = TimeoutError("response lost after write")
    escrow = AsyncMock()
    escrow.lock_v2 = AsyncMock(
        return_value=EscrowDetailResult(success=True, escrow_id="esc-1", status="locked")
    )
    escrow.refund_v2 = AsyncMock()
    service = TaskService(repository=repo, task_pool=pool, escrow_client=escrow)
    service.escrow = escrow

    with pytest.raises(TimeoutError):
        await service.create_task(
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

    escrow.refund_v2.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_keeps_delivery_when_escrow_already_submitted() -> None:
    task = _assigned()
    repo = AsyncMock()
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    pool = AsyncMock()
    escrow = AsyncMock()
    escrow.get_by_task.side_effect = [
        EscrowDetailResult(
            success=True, escrow_id="esc-1", status="in_progress", assignee_id="agent-1"
        ),
        EscrowDetailResult(
            success=True, escrow_id="esc-1", status="submitted", assignee_id="agent-1"
        ),
    ]
    escrow.submit_v2.side_effect = TimeoutError("response lost after submit")
    service = TaskService(repository=repo, task_pool=pool, escrow_client=escrow)

    result = await service.submit_task("task-lost-submit", "agent-1", "draft")
    assert result.status == TaskStatus.SUBMITTED
    assert result.submission == "draft"
    # Rollback CAS would rewrite the row back to in_progress.
    assert repo.compare_and_save.await_count == 1
