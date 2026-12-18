"""Repository-layer tests for ``compare_and_save`` (security audit H3).

We exercise the *Redis* implementation here because its CAS is two-phase
(Lua flips ``status``, then a regular ``save`` rewrites everything else),
and the contract that "no full save runs unless the Lua CAS won" is
worth pinning down explicitly. The PostgreSQL implementation does the
CAS in a single ``UPDATE ... WHERE status=?`` statement, which is
covered indirectly by ``tests/services/test_task_service_h3_concurrency.py``
through the service-layer contract — running real PG here would require
infra we don't have in unit tests.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from acn.core.entities.task import Task, TaskStatus
from acn.infrastructure.persistence.redis.task_repository import (
    RedisTaskRepository,
)


def _make_task() -> Task:
    return Task(
        task_id="t-cas",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title="cas",
        description="cas test",
        reward="0",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.COMPLETED,  # the *new* status the caller wants
    )


@pytest.fixture
def redis_client() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def repo(redis_client: AsyncMock) -> RedisTaskRepository:
    return RedisTaskRepository(redis_client)


class TestRedisCompareAndSave:
    async def test_winning_cas_then_runs_full_save(
        self, repo: RedisTaskRepository, redis_client: AsyncMock
    ) -> None:
        """CAS Lua returns 1 → caller's full ``save`` proceeds."""
        cas_script = AsyncMock(return_value=1)
        repo._cas_status_script = cas_script  # bypass register_script call

        with patch.object(repo, "save", new=AsyncMock()) as save_mock:
            won = await repo.compare_and_save(
                _make_task(), expected_status=TaskStatus.SUBMITTED
            )

        assert won is True
        cas_script.assert_awaited_once()
        # Lua got the right (expected, new) tuple — order matters for the script body
        assert cas_script.await_args.kwargs["args"] == [
            TaskStatus.SUBMITTED.value,
            TaskStatus.COMPLETED.value,
        ]
        save_mock.assert_awaited_once()

    async def test_losing_cas_short_circuits_before_save(
        self, repo: RedisTaskRepository
    ) -> None:
        """CAS Lua returns 0 → ``save`` MUST NOT run.

        This is the security-critical assertion: a losing concurrent caller
        must not overwrite the winner's row, otherwise the indexes (open /
        by_status) drift back to a pre-transition state and downstream
        listings expose a task that was already paid out as still pending.
        """
        cas_script = AsyncMock(return_value=0)
        repo._cas_status_script = cas_script

        with patch.object(repo, "save", new=AsyncMock()) as save_mock:
            won = await repo.compare_and_save(
                _make_task(), expected_status=TaskStatus.SUBMITTED
            )

        assert won is False
        save_mock.assert_not_awaited()

    async def test_lua_script_targets_the_correct_task_key(
        self, repo: RedisTaskRepository
    ) -> None:
        """Sanity: CAS keys argument must be ``acn:task:{task_id}``,
        otherwise we'd be CAS-ing the wrong row entirely."""
        cas_script = AsyncMock(return_value=1)
        repo._cas_status_script = cas_script

        with patch.object(repo, "save", new=AsyncMock()):
            await repo.compare_and_save(
                _make_task(), expected_status=TaskStatus.SUBMITTED
            )

        assert cas_script.await_args.kwargs["keys"] == ["acn:task:t-cas"]


class TestRedisSaveClearsAssignee:
    async def test_save_drops_cleared_assignee_fields(
        self, repo: RedisTaskRepository, redis_client: AsyncMock
    ) -> None:
        """A freed seat must not leave assignee_id in the Redis hash."""
        from contextlib import asynccontextmanager
        from unittest.mock import MagicMock

        task = Task(
            task_id="t-free",
            creator_type="human",
            creator_id="creator-1",
            creator_name="Creator",
            title="free",
            description="seat freed",
            status=TaskStatus.OPEN,
            assignee_id=None,
            assignee_name=None,
            assignee_type=None,
        )
        pipe = MagicMock()
        pipe.execute = AsyncMock()

        @asynccontextmanager
        async def _pipeline(*_args, **_kwargs):
            yield pipe

        redis_client.pipeline = _pipeline  # type: ignore[method-assign]
        with patch.object(repo, "find_by_id", new=AsyncMock(return_value=None)):
            await repo.save(task)

        dropped = set(redis_client.hdel.await_args.args[1:])
        assert {"assignee_id", "assignee_name", "assignee_type"} <= dropped
        stored = redis_client.hset.await_args.kwargs["mapping"]
        assert "assignee_id" not in stored
        assert stored["status"] == "open"


class TestRecordApprovedExit:
    async def test_writes_only_the_metadata_field(
        self, repo: RedisTaskRepository, redis_client: AsyncMock
    ) -> None:
        redis_client.exists = AsyncMock(return_value=1)
        redis_client.hget = AsyncMock(
            return_value=json.dumps({"board_id": "b", "approved_exits": {"old": True}})
        )
        redis_client.hset = AsyncMock()

        await repo.record_approved_exit("t-1", "part-9")

        redis_client.hset.assert_awaited_once()
        assert redis_client.hset.await_args.args[0] == "acn:task:t-1"
        mapping = redis_client.hset.await_args.kwargs["mapping"]
        assert set(mapping) == {"metadata"}
        stored = json.loads(mapping["metadata"])
        assert stored["board_id"] == "b"
        assert stored["approved_exits"] == {"old": True, "part-9": True}
        assert "approved_exit" not in stored
        assert "active_participants_count" not in mapping
        assert "status" not in mapping
        assert "assignee_id" not in mapping
        redis_client.hdel.assert_not_called()
