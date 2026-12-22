"""PostgreSQL reject-resubmit must overwrite the previous draft.

The submitted CAS used to require ``submitted_at IS NULL`` for every
transition into submitted, so a legal resubmit lost the write and the
service returned the old rejected row.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from acn.core.entities.task import Task, TaskStatus
from acn.infrastructure.persistence.postgres.models import TaskModel
from acn.infrastructure.persistence.postgres.task_repository import PostgresTaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import TaskService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("ACN_INTEGRATION_PG_URL"),
        reason="needs ACN_INTEGRATION_PG_URL pointing at a disposable async PG",
    ),
]


def _redis() -> AsyncMock:
    redis = AsyncMock()
    pending: list[object] = []

    def _get(key: object) -> AsyncMock:
        pending.append(key)
        return redis

    pipe = AsyncMock()
    pipe.__aenter__.return_value = pipe
    pipe.__aexit__.return_value = None
    pipe.get = MagicMock(side_effect=_get)

    async def _execute() -> list[int]:
        count = len(pending)
        pending.clear()
        return [0] * count

    pipe.execute = AsyncMock(side_effect=_execute)
    redis.pipeline = MagicMock(return_value=pipe)
    redis.get = AsyncMock(return_value=0)
    return redis


def _assigned() -> Task:
    return Task(
        task_id="task-pg-resubmit",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Delivery",
        description="Overwrite the draft",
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
        use_escrow=False,
    )


@pytest.fixture
async def pg_tasks():
    url = os.environ["ACN_INTEGRATION_PG_URL"]
    schema = "test_resubmit_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(TaskModel.__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repo = PostgresTaskRepository(factory, _redis())
        yield repo
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_reject_resubmit_overwrites_body_and_count(pg_tasks) -> None:
    repo = pg_tasks
    pool = TaskPool(repo)
    service = TaskService(repository=repo, task_pool=pool)
    await repo.save(_assigned())

    await service.submit_task(
        "task-pg-resubmit",
        "agent-1",
        "first draft",
        artifacts=[{"name": "v1.txt"}],
    )
    stored = await repo.find_by_id("task-pg-resubmit")
    assert stored is not None
    stored.reject(reviewer_id="creator-1", notes="rewrite")
    await repo.save(stored)

    result = await service.submit_task(
        "task-pg-resubmit",
        "agent-1",
        "second draft",
        artifacts=[{"name": "v2.txt"}],
    )
    assert result.status == TaskStatus.SUBMITTED
    assert result.submission == "second draft"

    fresh = await repo.find_by_id("task-pg-resubmit")
    assert fresh is not None
    assert fresh.status == TaskStatus.SUBMITTED
    assert fresh.submission == "second draft"
    assert fresh.submission_artifacts == [{"name": "v2.txt"}]
    assert fresh.resubmit_count == 1
    assert fresh.review_notes is None
    assert fresh.submitted_at is not None


@pytest.mark.asyncio
async def test_divergent_submit_cas_does_not_overwrite_winner(pg_tasks) -> None:
    repo = pg_tasks
    await repo.save(_assigned())
    first = await repo.find_by_id("task-pg-resubmit")
    assert first is not None
    first.submit("winner draft")
    won = await repo.compare_and_save(
        first,
        expected_status=TaskStatus.IN_PROGRESS,
        expected_assignment_id="asg-1",
    )
    assert won is True

    loser = Task(
        task_id="task-pg-resubmit",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Alice",
        title="Delivery",
        description="Overwrite the draft",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        metadata={"assignment_id": "asg-1"},
    )
    loser.submit("loser draft")
    lost = await repo.compare_and_save(
        loser,
        expected_status=TaskStatus.IN_PROGRESS,
        expected_assignment_id="asg-1",
    )
    assert lost is False
    stored = await repo.find_by_id("task-pg-resubmit")
    assert stored is not None
    assert stored.submission == "winner draft"
