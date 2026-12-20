"""Postgres board queries must read the same JSON path the writer stores.

``_task_to_model`` nests ``board_id`` under ``extra_metadata``. A board
query that looks at the top-level JSON key misses freshly written rows.
A write followed by ``find_by_board`` on the same ``AsyncSession`` must
also see the uncommitted row; opening a second connection would not.

Skipped unless ``ACN_INTEGRATION_PG_URL`` points at a disposable database.
Each test owns a random schema and never drops existing business tables.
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


def _task(
    task_id: str,
    *,
    board_id: str,
    status: TaskStatus = TaskStatus.OPEN,
    created_at: datetime | None = None,
) -> Task:
    return Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Board task",
        description="Board query consistency",
        status=status,
        created_at=created_at or datetime(2026, 1, 1, tzinfo=UTC),
        metadata={"board_id": board_id},
    )


@pytest.fixture
async def pg_board():
    url = os.environ["ACN_INTEGRATION_PG_URL"]
    schema = "test_board_" + uuid4().hex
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
        yield repo, factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_find_by_board_sees_committed_write(pg_board) -> None:
    repo, _factory = pg_board
    task = _task("board-task-1", board_id="tb_board")
    other = _task("other-task", board_id="tb_other")
    await repo.save(task)
    await repo.save(other)

    found = await repo.find_by_board("tb_board")

    assert [row.task_id for row in found] == ["board-task-1"]
    assert found[0].metadata.get("board_id") == "tb_board"


async def test_find_by_board_same_session_sees_uncommitted_write(pg_board) -> None:
    repo, factory = pg_board
    task = _task("board-task-session", board_id="tb_session")

    async with factory() as session:
        await repo.save(task, session=session)
        found = await repo.find_by_board("tb_session", session=session)
        outsider = await repo.find_by_board("tb_session")

        assert [row.task_id for row in found] == ["board-task-session"]
        assert outsider == []
        await session.commit()

    committed = await repo.find_by_board("tb_session")
    assert [row.task_id for row in committed] == ["board-task-session"]


async def test_find_by_board_filters_status_and_paginates(pg_board) -> None:
    repo, _factory = pg_board
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    await repo.save(_task("a", board_id="tb_page", created_at=stamp))
    await repo.save(_task("b", board_id="tb_page", created_at=stamp))
    await repo.save(_task("c", board_id="tb_page", created_at=stamp))
    await repo.save(
        _task("closed", board_id="tb_page", status=TaskStatus.CANCELLED, created_at=stamp)
    )
    await repo.save(_task("other", board_id="tb_other", created_at=stamp))

    first = await repo.find_by_board("tb_page", limit=2, status=TaskStatus.OPEN)
    second = await repo.find_by_board(
        "tb_page", limit=2, offset=2, status=TaskStatus.OPEN
    )

    assert [row.task_id for row in first] == ["c", "b"]
    assert [row.task_id for row in second] == ["a"]
