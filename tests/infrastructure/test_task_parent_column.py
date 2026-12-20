"""parent_task_id is a column. The metadata blob is only a legacy read."""

import importlib.util
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text

from acn.core.entities.task import Task, TaskStatus
from acn.infrastructure.persistence.postgres.models import TaskModel
from acn.infrastructure.persistence.postgres.task_repository import PostgresTaskRepository
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository


def _repo() -> PostgresTaskRepository:
    return PostgresTaskRepository.__new__(PostgresTaskRepository)


def _row(**overrides: object) -> TaskModel:
    values: dict = {
        "task_id": "child",
        "mode": "open",
        "status": "open",
        "creator_id": "owner",
        "creator_type": "human",
        "title": "Child",
        "description": "A child task",
        "reward_amount": "0",
        "reward_currency": "credits",
        "is_multi_participant": False,
        "completed_count": 0,
        "created_at": datetime(2026, 12, 17, tzinfo=UTC),
        "task_metadata": {},
    }
    values.update(overrides)
    return TaskModel(**values)


def test_column_is_the_parent_link() -> None:
    task = _repo()._model_to_task(_row(parent_task_id="root"))
    assert task.parent_task_id == "root"


def test_empty_column_backfills_leftover_metadata_parent() -> None:
    task = _repo()._model_to_task(
        _row(
            parent_task_id=None,
            task_metadata={"parent_task_id": "root", "extra_metadata": {"note": "x"}},
        )
    )
    assert task.parent_task_id == "root"
    assert task.metadata["note"] == "x"
    nested = _repo()._model_to_task(
        _row(
            parent_task_id=None,
            task_metadata={"extra_metadata": {"parent_task_id": "root", "note": "x"}},
        )
    )
    assert nested.parent_task_id == "root"
    blank = _repo()._model_to_task(
        _row(parent_task_id="", task_metadata={"parent_task_id": "root"})
    )
    assert blank.parent_task_id == "root"


def test_column_wins_over_legacy_metadata() -> None:
    task = _repo()._model_to_task(
        _row(parent_task_id="root", task_metadata={"parent_task_id": "old"})
    )
    assert task.parent_task_id == "root"


def test_save_preserves_nested_parent_until_column_is_set() -> None:
    task = Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        parent_task_id=None,
        metadata={"parent_task_id": "root", "note": "x"},
    )
    row = _repo()._task_to_model(task)
    assert row.parent_task_id is None
    assert row.task_metadata["extra_metadata"]["parent_task_id"] == "root"


def test_save_writes_the_column_and_leaves_metadata() -> None:
    task = Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        parent_task_id="root",
        metadata={"note": "x"},
    )
    row = _repo()._task_to_model(task)
    assert row.parent_task_id == "root"
    assert "parent_task_id" not in (row.task_metadata or {})
    assert row.task_metadata["extra_metadata"] == {"note": "x"}


def test_redis_hash_field_wins() -> None:
    repo = RedisTaskRepository.__new__(RedisTaskRepository)
    task = repo._dict_to_task(
        {
            "task_id": "child",
            "creator_type": "human",
            "creator_id": "owner",
            "creator_name": "Owner",
            "title": "Child",
            "description": "A child task",
            "status": "open",
            "parent_task_id": "root",
            "metadata": '{"parent_task_id": "old", "note": "x"}',
        }
    )
    assert task.parent_task_id == "root"
    assert task.metadata == {"note": "x"}


def test_missing_hash_field_backfills_leftover_metadata_parent() -> None:
    repo = RedisTaskRepository.__new__(RedisTaskRepository)
    task = repo._dict_to_task(
        {
            "task_id": "child",
            "creator_type": "human",
            "creator_id": "owner",
            "creator_name": "Owner",
            "title": "Child",
            "description": "A child task",
            "status": "open",
            "metadata": '{"parent_task_id": "root", "note": "x"}',
        }
    )
    assert task.parent_task_id == "root"
    assert task.metadata == {"note": "x"}


def _child() -> Task:
    return Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        status=TaskStatus.OPEN,
        parent_task_id="new-parent",
        metadata={"note": "x", "parent_task_id": "from-metadata"},
    )


def _update_params(stmt: object) -> dict:
    return stmt.compile().params  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_postgres_update_persists_parent_column() -> None:
    repo = _repo()
    session = AsyncMock()
    session.get.return_value = _row(
        parent_task_id="old",
        task_metadata={"parent_task_id": "old", "extra_metadata": {"note": "x"}},
    )
    await repo.save(_child(), session=session)
    written = _update_params(session.execute.await_args.args[0])
    assert written["parent_task_id"] == "new-parent"
    assert "parent_task_id" not in written["metadata"]
    assert written["metadata"]["extra_metadata"] == {"note": "x"}

    result = MagicMock()
    result.rowcount = 1
    session.execute.return_value = result
    await repo.compare_and_save(_child(), TaskStatus.OPEN, session=session)
    written = _update_params(session.execute.await_args.args[0])
    assert written["parent_task_id"] == "new-parent"
    assert "parent_task_id" not in written["metadata"]
    assert written["metadata"]["extra_metadata"] == {"note": "x"}


class _Pipe:
    async def __aenter__(self) -> "_Pipe":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def zadd(self, *args: object, **kwargs: object) -> "_Pipe":
        return self

    def zrem(self, *args: object, **kwargs: object) -> "_Pipe":
        return self

    def sadd(self, *args: object, **kwargs: object) -> "_Pipe":
        return self

    def srem(self, *args: object, **kwargs: object) -> "_Pipe":
        return self

    async def execute(self) -> list[object]:
        return []


class _MemRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    async def hdel(self, key: str, *fields: str) -> int:
        bucket = self.hashes.get(key)
        if not bucket:
            return 0
        removed = 0
        for field in fields:
            if field in bucket:
                del bucket[field]
                removed += 1
        return removed

    def pipeline(self, transaction: bool = False) -> _Pipe:
        del transaction
        return _Pipe()


@pytest.mark.asyncio
async def test_redis_update_persists_parent_and_strips_metadata() -> None:
    redis = _MemRedis()
    redis.hashes["acn:task:child"] = {
        "task_id": "child",
        "creator_type": "human",
        "creator_id": "owner",
        "creator_name": "Owner",
        "title": "Child",
        "description": "A child task",
        "status": "open",
        "parent_task_id": "old",
        "metadata": json.dumps({"parent_task_id": "old", "note": "x"}),
        "created_at": "2026-12-17T00:00:00+00:00",
    }
    repo = RedisTaskRepository(redis)  # type: ignore[arg-type]
    loaded = await repo.find_by_id("child")
    assert loaded is not None
    assert loaded.parent_task_id == "old"
    assert loaded.metadata == {"note": "x"}

    loaded.parent_task_id = "new-parent"
    loaded.metadata["parent_task_id"] = "from-metadata"
    await repo.save(loaded)

    stored = redis.hashes["acn:task:child"]
    assert stored["parent_task_id"] == "new-parent"
    saved_meta = json.loads(stored["metadata"])
    assert saved_meta == {"note": "x"}


def _migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "a9c0e1f2b3d4_add_tasks_parent_task_id.py"
    )
    spec = importlib.util.spec_from_file_location("mig_a9c0e1f2b3d4", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _postgres_engine():
    raw = os.environ.get("ACN_INTEGRATION_PG_URL", "postgresql+psycopg2://localhost/postgres")
    url = raw.replace("+asyncpg", "+psycopg2")
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"postgres unavailable: {exc}")
    return engine


def _meta(value: object) -> dict | None:
    if value is None:
        return None
    if isinstance(value, str):
        loaded = json.loads(value)
        assert isinstance(loaded, dict)
        return loaded
    assert isinstance(value, dict)
    return value


def test_migration_copies_parent_out_of_metadata() -> None:
    engine = _postgres_engine()
    schema = "acn_mig_a9c0e1f2b3d4"
    migration = _migration()
    try:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'SET search_path TO "{schema}"'))
            conn.execute(text("CREATE TABLE tasks (task_id text PRIMARY KEY, metadata jsonb)"))
            conn.execute(
                text(
                    "INSERT INTO tasks (task_id, metadata) VALUES "
                    "(:task_id, CAST(:metadata AS jsonb))"
                ),
                [
                    {
                        "task_id": "with-parent",
                        "metadata": json.dumps(
                            {
                                "parent_task_id": "root",
                                "group_id": "g",
                                "extra_metadata": {"note": "x"},
                            }
                        ),
                    },
                    {
                        "task_id": "no-parent",
                        "metadata": json.dumps(
                            {"group_id": "g", "extra_metadata": {"note": "keep"}}
                        ),
                    },
                    {"task_id": "empty-meta", "metadata": json.dumps({})},
                ],
            )
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                migration.upgrade()
            rows = {
                row.task_id: row
                for row in conn.execute(
                    text("SELECT task_id, parent_task_id, metadata FROM tasks")
                )
            }
        copied = rows["with-parent"]
        assert copied.parent_task_id == "root"
        copied_meta = _meta(copied.metadata)
        assert copied_meta is not None
        assert "parent_task_id" not in copied_meta
        assert copied_meta["group_id"] == "g"
        assert copied_meta["extra_metadata"] == {"note": "x"}

        untouched = rows["no-parent"]
        assert untouched.parent_task_id is None
        assert _meta(untouched.metadata) == {
            "group_id": "g",
            "extra_metadata": {"note": "keep"},
        }

        empty = rows["empty-meta"]
        assert empty.parent_task_id is None
        assert _meta(empty.metadata) == {}
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def _nested_migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "c4d5e6f7a8b9_backfill_nested_parent_task_id.py"
    )
    spec = importlib.util.spec_from_file_location("mig_c4d5e6f7a8b9", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nested_migration_copies_extra_metadata_parent() -> None:
    engine = _postgres_engine()
    schema = "acn_mig_c4d5e6f7a8b9"
    migration = _nested_migration()
    try:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'SET search_path TO "{schema}"'))
            conn.execute(
                text(
                    "CREATE TABLE tasks ("
                    "task_id text PRIMARY KEY, "
                    "parent_task_id text, "
                    "metadata jsonb)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO tasks (task_id, parent_task_id, metadata) VALUES "
                    "(:task_id, :parent_task_id, CAST(:metadata AS jsonb))"
                ),
                [
                    {
                        "task_id": "nested-parent",
                        "parent_task_id": None,
                        "metadata": json.dumps(
                            {
                                "extra_metadata": {
                                    "parent_task_id": "root",
                                    "note": "x",
                                }
                            }
                        ),
                    },
                    {
                        "task_id": "already-set",
                        "parent_task_id": "kept",
                        "metadata": json.dumps(
                            {"extra_metadata": {"parent_task_id": "ignored"}}
                        ),
                    },
                ],
            )
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                migration.upgrade()
            rows = {
                row.task_id: row
                for row in conn.execute(
                    text("SELECT task_id, parent_task_id, metadata FROM tasks")
                )
            }
        copied = rows["nested-parent"]
        assert copied.parent_task_id == "root"
        copied_meta = _meta(copied.metadata)
        assert copied_meta is not None
        assert copied_meta["extra_metadata"] == {"note": "x"}
        kept = rows["already-set"]
        assert kept.parent_task_id == "kept"
        kept_meta = _meta(kept.metadata)
        assert kept_meta is not None
        assert "parent_task_id" not in kept_meta.get("extra_metadata", {})
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
