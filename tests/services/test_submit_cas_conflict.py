"""A lost submit write with different content is a conflict, not a silent return."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.services.task_service import TaskService, TaskStatusConflict


def _in_progress() -> Task:
    return Task(
        task_id="task-cas",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="CAS",
        description="CAS",
        reward="0",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        assignee_name="Solver",
        assignee_type="agent",
        assigned_at=datetime(2026, 12, 1, tzinfo=UTC),
        metadata={"assignment_id": "asg-1"},
    )


@pytest.mark.asyncio
async def test_lost_submit_with_different_body_raises_conflict() -> None:
    stored = _in_progress()
    winner = _in_progress()
    winner.submit("winner draft")

    repo = AsyncMock()
    repo.find_by_id.side_effect = [stored, winner]
    repo.compare_and_save.return_value = False
    pool = AsyncMock()
    service = TaskService(repository=repo, task_pool=pool)

    with pytest.raises(TaskStatusConflict):
        await service.submit_task("task-cas", "agent-1", "loser draft")
