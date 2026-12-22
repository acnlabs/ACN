"""Redis assignment-scoped submit must persist the delivery payload.

The seat CAS used to write status, metadata, and assignee fields only.
A later connection then saw ``submitted`` with an empty body.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest
import redis.asyncio as redis

from acn.core.entities.task import Task, TaskStatus
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import TaskService


def _assigned() -> Task:
    return Task(
        task_id="task-submit-redis",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Delivery",
        description="Persist the body",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        assignee_name="Solver",
        assignee_type="agent",
        assigned_at=datetime(2026, 12, 1, tzinfo=UTC),
        metadata={"assignment_id": "asg-1"},
        max_resubmit_attempts=3,
    )


async def _wired() -> tuple[RedisTaskRepository, TaskService, redis.Redis]:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/14")
    client = redis.from_url(redis_url, decode_responses=False)
    await client.flushdb()
    repo = RedisTaskRepository(client)
    pool = TaskPool(repo)
    service = TaskService(repository=repo, task_pool=pool)
    return repo, service, client


@pytest.mark.asyncio
async def test_first_submit_reread_keeps_body_artifacts_and_time() -> None:
    repo, service, client = await _wired()
    try:
        await repo.save(_assigned())
        artifacts = [{"name": "notes.txt", "uri": "acn://blob/1"}]
        submitted = await service.submit_task(
            "task-submit-redis",
            "agent-1",
            "first draft",
            artifacts=artifacts,
        )
        assert submitted.status == TaskStatus.SUBMITTED
        assert submitted.submission == "first draft"

        fresh = RedisTaskRepository(client)
        stored = await fresh.find_by_id("task-submit-redis")
        assert stored is not None
        assert stored.status == TaskStatus.SUBMITTED
        assert stored.submission == "first draft"
        assert stored.submission_artifacts == artifacts
        assert stored.submitted_at is not None
        assert stored.resubmit_count == 0
    finally:
        await client.flushdb()
        await client.aclose()


@pytest.mark.asyncio
async def test_resubmit_reread_overwrites_draft_and_clears_review() -> None:
    repo, service, client = await _wired()
    try:
        await repo.save(_assigned())
        await service.submit_task(
            "task-submit-redis",
            "agent-1",
            "first draft",
            artifacts=[{"name": "v1.txt"}],
        )
        rejected = await repo.find_by_id("task-submit-redis")
        assert rejected is not None
        rejected.reject(reviewer_id="creator-1", notes="try again")
        await repo.save(rejected)

        await service.submit_task(
            "task-submit-redis",
            "agent-1",
            "second draft",
            artifacts=[{"name": "v2.txt"}],
        )
        fresh = RedisTaskRepository(client)
        stored = await fresh.find_by_id("task-submit-redis")
        assert stored is not None
        assert stored.status == TaskStatus.SUBMITTED
        assert stored.submission == "second draft"
        assert stored.submission_artifacts == [{"name": "v2.txt"}]
        assert stored.submitted_at is not None
        assert stored.review_notes is None
        assert stored.resubmit_count == 1
    finally:
        await client.flushdb()
        await client.aclose()


@pytest.mark.asyncio
async def test_failed_submit_cas_does_not_leave_partial_delivery() -> None:
    repo, _service, client = await _wired()
    try:
        task = _assigned()
        await repo.save(task)
        task.submit("should not stick", [{"name": "x.txt"}])
        won = await repo.compare_and_save(
            task,
            expected_status=TaskStatus.OPEN,
            expected_assignment_id="asg-1",
        )
        assert won is False
        stored = await repo.find_by_id("task-submit-redis")
        assert stored is not None
        assert stored.status == TaskStatus.IN_PROGRESS
        assert stored.submission is None
        assert stored.submitted_at is None
    finally:
        await client.flushdb()
        await client.aclose()
