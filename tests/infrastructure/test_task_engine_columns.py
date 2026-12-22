"""Engine task fields are Postgres columns. Business keys stay in metadata."""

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


def _task() -> Task:
    return Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        status=TaskStatus.OPEN,
        task_type="review",
        group_id="squad",
        assignee_name="Ada",
        assignee_type="agent",
        assigned_at=datetime(2026, 12, 17, 1, tzinfo=UTC),
        submission="done",
        submission_artifacts=[{"kind": "note"}],
        submitted_at=datetime(2026, 12, 17, 2, tzinfo=UTC),
        review_notes="ok",
        reviewed_by="owner",
        completion_mode="competitive",
        require_join_approval=True,
        auto_approve=True,
        allow_repeat_by_same=True,
        invited_agent_ids=["ada"],
        max_resubmit_attempts=2,
        resubmit_count=1,
        completed_at=datetime(2026, 12, 17, 3, tzinfo=UTC),
        use_escrow=True,
        total_budget="4",
        subnet_slug="sn-paperclip",
        dispatch_address="https://hooks.example/acn",
        dispatch_key="subnet:sn-paperclip",
        metadata={
            "board_id": "board-1",
            "ui_spec": {"x": 1},
            "harness_url": "https://old.example",
            "harness_secret": "old",
        },
    )


_PROMOTED = (
    "creator_name",
    "task_type",
    "assignee_name",
    "assignee_type",
    "assigned_at",
    "submission",
    "submission_artifacts",
    "submitted_at",
    "review_notes",
    "reviewed_by",
    "completion_mode",
    "require_join_approval",
    "auto_approve",
    "allow_repeat_by_same",
    "invited_agent_ids",
    "group_id",
    "max_resubmit_attempts",
    "resubmit_count",
    "completed_at",
    "dispatch_address",
    "dispatch_key",
)


def test_read_uses_columns_and_ignores_leftover_metadata() -> None:
    task = _repo()._model_to_task(
        _row(
            creator_name="Owner",
            task_type="review",
            assignee_name="Ada",
            assignee_type="agent",
            assigned_at=datetime(2026, 12, 17, 1, tzinfo=UTC),
            submission="done",
            submission_artifacts=[{"kind": "note"}],
            submitted_at=datetime(2026, 12, 17, 2, tzinfo=UTC),
            review_notes="ok",
            reviewed_by="owner",
            completion_mode="competitive",
            require_join_approval=True,
            auto_approve=True,
            allow_repeat_by_same=True,
            invited_agent_ids=["ada"],
            group_id="squad",
            max_resubmit_attempts=2,
            resubmit_count=1,
            completed_at=datetime(2026, 12, 17, 3, tzinfo=UTC),
            dispatch_address="https://hooks.example/acn",
            dispatch_key="subnet:sn-paperclip",
            task_metadata={
                "group_id": "old",
                "task_type": "stale",
                "require_join_approval": False,
                "use_escrow": True,
                "total_budget": "4",
                "extra_metadata": {
                    "board_id": "board-1",
                    "harness_url": "https://old.example",
                    "harness_secret": "old",
                },
            },
        )
    )
    source = _task()
    for field in _PROMOTED:
        assert getattr(task, field) == getattr(source, field), field
    assert task.use_escrow is True
    assert task.total_budget == "4"
    assert task.metadata == {"board_id": "board-1"}


def test_empty_columns_ignore_leftover_engine_keys() -> None:
    task = _repo()._model_to_task(
        _row(
            task_metadata={
                "group_id": "old",
                "extra_metadata": {
                    "harness_url": "https://old.example",
                    "harness_secret": "old",
                    "board_id": "b",
                },
            }
        )
    )
    assert task.group_id is None
    assert task.task_type == "general"
    assert task.dispatch_address is None
    assert task.dispatch_key is None
    assert task.metadata == {"board_id": "b"}


def test_write_puts_engine_fields_on_columns() -> None:
    source = _task()
    row = _repo()._task_to_model(source)
    for field in _PROMOTED:
        assert getattr(row, field) == getattr(source, field), field
    blob = row.task_metadata or {}
    for key in _PROMOTED:
        assert key not in blob, key
    assert "harness_url" not in blob
    assert "harness_secret" not in blob
    assert blob["use_escrow"] is True
    assert blob["total_budget"] == "4"
    assert blob["extra_metadata"] == {"board_id": "board-1", "ui_spec": {"x": 1}}


def test_raw_harness_secret_is_not_persisted() -> None:
    raw = _task()
    raw.dispatch_key = "s3cr3t"
    stored = _repo()._task_to_model(raw)
    assert stored.dispatch_address == "https://hooks.example/acn"
    assert stored.dispatch_key == "subnet:sn-paperclip"
    assert "s3cr3t" not in json.dumps(stored.task_metadata)
    dropped = _task()
    dropped.subnet_slug = None
    dropped.dispatch_key = "s3cr3t"
    assert _repo()._task_to_model(dropped).dispatch_key is None


def _params(stmt: object) -> dict:
    return stmt.compile().params  # type: ignore[attr-defined]


def _assert_written_columns(written: dict) -> None:
    source = _task()
    for field in _PROMOTED:
        assert written[field] == getattr(source, field), field
        assert field not in written["metadata"], field
    extra = written["metadata"]["extra_metadata"]
    assert extra == {"board_id": "board-1", "ui_spec": {"x": 1}}
    for key in ("harness_url", "harness_secret", "dispatch_address", "dispatch_key"):
        assert key not in extra


@pytest.mark.asyncio
async def test_update_persists_engine_columns() -> None:
    repo = _repo()
    session = AsyncMock()
    session.get.return_value = _row()
    await repo.save(_task(), session=session)
    written = _params(session.execute.await_args.args[0])
    _assert_written_columns(written)

    result = MagicMock()
    result.rowcount = 1
    session.execute.return_value = result
    await repo.compare_and_save(_task(), TaskStatus.OPEN, session=session)
    written = _params(session.execute.await_args.args[0])
    _assert_written_columns(written)


def _migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "b7c8d9e0f1a2_promote_task_engine_columns.py"
    )
    spec = importlib.util.spec_from_file_location("mig_b7c8d9e0f1a2", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _postgres_engine():
    raw = os.environ.get(
        "ACN_INTEGRATION_PG_URL",
        "postgresql+psycopg2://localhost/postgres",
    )
    engine = create_engine(raw.replace("+asyncpg", "+psycopg2"))
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"postgres unavailable: {exc}")
    return engine


def _as_dict(value: object) -> dict | None:
    if value is None:
        return None
    if isinstance(value, str):
        loaded = json.loads(value)
        assert isinstance(loaded, dict)
        return loaded
    assert isinstance(value, dict)
    return value


def test_migration_copies_engine_fields_and_keeps_business_keys() -> None:
    engine = _postgres_engine()
    schema = "acn_mig_b7c8d9e0f1a2"
    migration = _migration()
    try:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'SET search_path TO "{schema}"'))
            conn.execute(
                text(
                    "CREATE TABLE tasks ("
                    "task_id text PRIMARY KEY, "
                    "mode text NOT NULL, "
                    "subnet_slug text, "
                    "metadata jsonb)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO tasks (task_id, mode, subnet_slug, metadata) "
                    "VALUES (:task_id, :mode, :subnet_slug, CAST(:metadata AS jsonb))"
                ),
                [
                    {
                        "task_id": "engine",
                        "mode": "assigned",
                        "subnet_slug": "sn-paperclip",
                        "metadata": json.dumps(
                            {
                                "creator_name": "Owner",
                                "task_type": "review",
                                "assignee_name": "Ada",
                                "assignee_type": "agent",
                                "assigned_at": "2026-12-17T01:00:00+00:00",
                                "submission": "done",
                                "submission_artifacts": [{"kind": "note"}],
                                "submitted_at": "2026-12-17T02:00:00+00:00",
                                "review_notes": "ok",
                                "reviewed_by": "owner",
                                "completion_mode": "competitive",
                                "require_join_approval": False,
                                "auto_approve": True,
                                "allow_repeat_by_same": True,
                                "invited_agent_ids": ["ada"],
                                "group_id": "squad",
                                "max_resubmit_attempts": 2,
                                "resubmit_count": 2,
                                "completed_at": "2026-12-17T03:00:00+00:00",
                                "use_escrow": True,
                                "extra_metadata": {
                                    "board_id": "board-1",
                                    "ui_spec": {"x": 1},
                                    "harness_url": "https://hooks.example/acn",
                                    "harness_secret": "s3cr3t",
                                },
                            }
                        ),
                    },
                    {
                        "task_id": "plain",
                        "mode": "open",
                        "subnet_slug": None,
                        "metadata": json.dumps(
                            {"extra_metadata": {"board_id": "board-2", "org_id": "org-1"}}
                        ),
                    },
                ],
            )
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                migration.upgrade()
            rows = {
                row.task_id: row
                for row in conn.execute(text("SELECT * FROM tasks"))
            }
        engine_row = rows["engine"]
        assert engine_row.creator_name == "Owner"
        assert engine_row.task_type == "review"
        assert engine_row.assignee_name == "Ada"
        assert engine_row.assignee_type == "agent"
        assert engine_row.assigned_at is not None
        assert engine_row.submission == "done"
        assert engine_row.submission_artifacts == [{"kind": "note"}]
        assert engine_row.submitted_at is not None
        assert engine_row.review_notes == "ok"
        assert engine_row.reviewed_by == "owner"
        assert engine_row.completion_mode == "competitive"
        assert engine_row.require_join_approval is False
        assert engine_row.auto_approve is True
        assert engine_row.allow_repeat_by_same is True
        assert engine_row.invited_agent_ids == ["ada"]
        assert engine_row.group_id == "squad"
        assert engine_row.max_resubmit_attempts == 2
        assert engine_row.resubmit_count == 2
        assert engine_row.completed_at is not None
        assert engine_row.dispatch_address == "https://hooks.example/acn"
        assert engine_row.dispatch_key == "subnet:sn-paperclip"
        assert "s3cr3t" not in (engine_row.dispatch_key or "")
        blob = _as_dict(engine_row.metadata)
        assert blob is not None
        for key in _PROMOTED:
            if key in ("dispatch_address", "dispatch_key"):
                continue
            assert key not in blob, key
        for key in ("harness_url", "harness_secret", "dispatch_address", "dispatch_key"):
            assert key not in blob["extra_metadata"]
        assert blob["use_escrow"] is True
        assert blob["extra_metadata"] == {"board_id": "board-1", "ui_spec": {"x": 1}}

        plain = rows["plain"]
        assert plain.group_id is None
        assert plain.task_type == "general"
        assert plain.require_join_approval is False
        assert plain.dispatch_address is None
        assert plain.dispatch_key is None
        assert _as_dict(plain.metadata) == {
            "extra_metadata": {"board_id": "board-2", "org_id": "org-1"}
        }
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_migration_keeps_running_when_resubmit_values_are_out_of_range() -> None:
    """Historical values outside int4 must not abort the column promotion."""
    engine = _postgres_engine()
    schema = "acn_mig_b7c8d9e0f1a2_range"
    migration = _migration()
    try:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'SET search_path TO "{schema}"'))
            conn.execute(
                text(
                    "CREATE TABLE tasks ("
                    "task_id text PRIMARY KEY, "
                    "mode text NOT NULL, "
                    "subnet_slug text, "
                    "metadata jsonb)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO tasks (task_id, mode, metadata) "
                    "VALUES (:task_id, 'open', CAST(:metadata AS jsonb))"
                ),
                [
                    {
                        "task_id": "too-big",
                        "metadata": json.dumps(
                            {
                                "max_resubmit_attempts": 2147483648,
                                "resubmit_count": 1,
                            }
                        ),
                    },
                    {
                        "task_id": "huge-text",
                        "metadata": json.dumps(
                            {
                                "max_resubmit_attempts": "9999999999999",
                                "resubmit_count": "9999999999999",
                            }
                        ),
                    },
                    {
                        "task_id": "in-range",
                        "metadata": json.dumps(
                            {"max_resubmit_attempts": 2, "resubmit_count": 3}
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
                    text(
                        "SELECT task_id, max_resubmit_attempts, resubmit_count "
                        "FROM tasks"
                    )
                )
            }
        assert rows["too-big"].max_resubmit_attempts is None
        assert rows["too-big"].resubmit_count == 1
        assert rows["huge-text"].max_resubmit_attempts is None
        assert rows["huge-text"].resubmit_count == 0
        assert rows["in-range"].max_resubmit_attempts == 2
        assert rows["in-range"].resubmit_count == 3
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
