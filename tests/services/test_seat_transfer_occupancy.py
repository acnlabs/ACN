"""Seat-transfer confirmation must not stick, and must not clear a new escrow.

A second exit operation cannot take an assignment that is already exiting.
A definite escrow-clear failure drops that hold so the old assignee can submit.
A later assignment's leave offer survives the reopen cleanup.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis

from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository
from acn.infrastructure.persistence.seat_exit import (
    claim_seat_exit,
    release_seat_exit,
    single_offer_clear_allowed,
)
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import EscrowClearFailed, TaskService, TaskStatusConflict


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
        "metadata": {
            "assignment_id": "asg-old",
            "seat_release_offer": {
                "applicant_id": "agent-old",
                "task_id": "task-single",
                "assignment_id": "asg-old",
            },
        },
    }
    fields.update(overrides)
    return Task(**fields)


async def _wired() -> tuple[RedisTaskRepository, TaskService]:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/15")
    client = redis.from_url(redis_url, decode_responses=False)
    await client.flushdb()
    repo = RedisTaskRepository(client)
    service = TaskService(repository=repo, task_pool=TaskPool(repo))
    return repo, service


def _assigned(*, status: str = "in_progress", assignee: str | None = "agent-old") -> EscrowDetailResult:
    return EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status=status,
        assignee_id=assignee,
    )


def _cleared() -> EscrowDetailResult:
    return EscrowDetailResult(success=True, escrow_id="esc-1", status="locked", assignee_id=None)


def _escrow() -> AsyncMock:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = _assigned()
    escrow.clear_assignee.return_value = _cleared()
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="submitted"
    )
    return escrow


def _offer(assignment_id: str) -> dict[str, str]:
    return {
        "applicant_id": "agent-old",
        "task_id": "task-single",
        "assignment_id": assignment_id,
    }


def test_exit_hold_is_exclusive_to_the_winning_operation() -> None:
    metadata = {"assignment_id": "asg-old", "seat_release_offer": _offer("asg-old")}
    assert claim_seat_exit(
        metadata,
        applicant_id="agent-old",
        expected_assignment_id="asg-old",
        require_offer=True,
        operation_id="op-winner",
    )
    loser = dict(metadata)
    assert (
        claim_seat_exit(
            loser,
            applicant_id="agent-old",
            expected_assignment_id="asg-old",
            require_offer=True,
            operation_id="op-loser",
        )
        is False
    )
    assert loser["seat_exit_operation_id"] == "op-winner"
    assert claim_seat_exit(
        metadata,
        applicant_id="agent-old",
        expected_assignment_id="asg-old",
        require_offer=True,
        operation_id="op-winner",
    )
    assert (
        release_seat_exit(
            metadata,
            expected_assignment_id="asg-old",
            operation_id="op-loser",
        )
        is False
    )
    assert metadata["seat_exit_assignment_id"] == "asg-old"
    assert release_seat_exit(
        metadata,
        expected_assignment_id="asg-old",
        operation_id="op-winner",
    )
    assert "seat_exit_assignment_id" not in metadata


def test_offer_cleanup_keeps_a_newer_assignment() -> None:
    newer = {
        "assignment_id": "asg-new",
        "seat_release_offer": _offer("asg-new"),
    }
    assert single_offer_clear_allowed(newer, "asg-old") is False
    stale = {"seat_release_offer": _offer("asg-old")}
    assert single_offer_clear_allowed(stale, "asg-old") is True


async def _occupy(repo: RedisTaskRepository, operation_id: str) -> bool:
    return await repo.occupy_seat_exit(
        "task-single",
        applicant_id="agent-old",
        expected_assignment_id="asg-old",
        operation_id=operation_id,
    )


@pytest.mark.asyncio
async def test_same_assignment_cannot_be_occupied_by_another_operation() -> None:
    repo, _service = await _wired()
    await repo.save(_single())

    assert await _occupy(repo, "op-winner") is True
    assert await _occupy(repo, "op-loser") is False
    assert await _occupy(repo, "op-winner") is True

    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.seat_exit_assignment_id() == "asg-old"
    assert stored.assignee_id == "agent-old"
    assert stored.status == TaskStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_definite_clear_failure_releases_occupancy_and_allows_submit() -> None:
    repo, service = await _wired()
    await repo.save(_single())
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
    assert stored.seat_exit_assignment_id() is None

    submitted = await service.submit_task("task-single", "agent-old", "done")
    assert submitted.status == TaskStatus.SUBMITTED
    assert submitted.submission == "done"
    escrow.clear_assignee.assert_awaited_once()
    assert escrow.clear_assignee.await_args.kwargs["assignment_id"] == "asg-old"


@pytest.mark.asyncio
async def test_unknown_clear_keeps_the_hold_until_lookup_shows_the_outcome() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    escrow = _escrow()
    lookups = {"n": 0}

    async def _lookup(*_args, **_kwargs):
        lookups["n"] += 1
        if lookups["n"] == 1:
            return _assigned()
        return EscrowDetailResult(success=False, escrow_id="esc-1", error="timeout")

    async def _clear(*_args, **_kwargs):
        raise ConnectionError("lost response")

    escrow.get_by_task.side_effect = _lookup
    escrow.clear_assignee.side_effect = _clear
    service.escrow = escrow

    with pytest.raises(EscrowClearFailed):
        await service.confirm_seat_release("task-single", "creator-1")

    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.seat_exit_assignment_id() == "asg-old"
    assert stored.assignee_id == "agent-old"
    assert stored.status == TaskStatus.IN_PROGRESS
    with pytest.raises(TaskStatusConflict, match="seat_exit"):
        await service.submit_task("task-single", "agent-old", "done")


@pytest.mark.asyncio
async def test_unknown_clear_reopens_when_lookup_shows_the_old_escrow_cleared() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    escrow = _escrow()
    lookups = {"n": 0}

    async def _lookup(*_args, **_kwargs):
        lookups["n"] += 1
        if lookups["n"] == 1:
            return _assigned()
        return _cleared()

    async def _clear(*_args, **_kwargs):
        raise ConnectionError("lost response")

    escrow.get_by_task.side_effect = _lookup
    escrow.clear_assignee.side_effect = _clear
    service.escrow = escrow

    confirmed = await service.confirm_seat_release("task-single", "creator-1")
    assert confirmed.status == TaskStatus.OPEN
    assert confirmed.assignee_id is None
    assert confirmed.seat_exit_assignment_id() is None
    escrow.clear_assignee.assert_awaited_once()
    assert escrow.clear_assignee.await_args.kwargs["assignment_id"] == "asg-old"


@pytest.mark.asyncio
async def test_second_confirm_does_not_clear_the_new_escrow() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    escrow = _escrow()
    first_inside_clear = asyncio.Event()
    release_first = asyncio.Event()
    clears: list[str | None] = []
    bound = {"assignee": "agent-old"}

    async def _clear(*_args, **kwargs):
        clears.append(kwargs.get("assignment_id"))
        if len(clears) == 1:
            first_inside_clear.set()
            await release_first.wait()
        bound["assignee"] = None
        return _cleared()

    escrow.clear_assignee.side_effect = _clear
    service.escrow = escrow

    first = asyncio.create_task(service.confirm_seat_release("task-single", "creator-1"))
    await asyncio.wait_for(first_inside_clear.wait(), timeout=2)

    try:
        with pytest.raises(TaskStatusConflict):
            await asyncio.wait_for(
                service.confirm_seat_release("task-single", "creator-1"),
                timeout=2,
            )
        assert clears == ["asg-old"]
    finally:
        release_first.set()
    confirmed = await asyncio.wait_for(first, timeout=2)
    assert confirmed.status == TaskStatus.OPEN
    assert confirmed.assignee_id is None

    opened = await repo.find_by_id("task-single")
    assert opened is not None
    opened.accept("agent-new", "New")
    await repo.save(opened)
    bound["assignee"] = "agent-new"

    assert bound["assignee"] == "agent-new"
    assert clears == ["asg-old"]
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.assignee_id == "agent-new"
    assert stored.live_assignment_id() not in (None, "asg-old")
    assert stored.seat_exit_assignment_id() is None


@pytest.mark.asyncio
async def test_reopen_cleanup_keeps_the_new_assignment_offer() -> None:
    repo, service = await _wired()
    await repo.save(_single())
    service.escrow = _escrow()
    original = repo.clear_seat_release_offers

    async def _interleave(task_id: str, **kwargs):
        stored = await RedisTaskRepository.find_by_id(repo, task_id)
        assert stored is not None
        assert stored.status == TaskStatus.OPEN
        stored.accept("agent-new", "New")
        live = stored.live_assignment_id()
        metadata = dict(stored.metadata)
        metadata["seat_release_offer"] = {
            "applicant_id": "agent-new",
            "task_id": task_id,
            "assignment_id": live,
        }
        stored.metadata = metadata
        await repo.save(stored)
        await original(task_id, **kwargs)

    repo.clear_seat_release_offers = _interleave  # type: ignore[method-assign]
    await service.free_seat("task-single", assignment_id="asg-old")

    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.assignee_id == "agent-new"
    offer = stored.metadata.get("seat_release_offer")
    assert isinstance(offer, dict)
    assert offer["applicant_id"] == "agent-new"
    assert offer["assignment_id"] == stored.live_assignment_id()
    assert offer["assignment_id"] != "asg-old"
