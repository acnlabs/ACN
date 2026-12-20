"""Seat-release offer must not clobber a submission or a later occupant."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest
import redis.asyncio as redis

from acn.core.entities.task import Participation, ParticipationStatus, Task, TaskStatus
from acn.infrastructure.persistence.redis.task_repository import RedisTaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.task_service import TaskService, TaskStatusConflict


def _single(**overrides) -> Task:
    fields = {
        "task_id": "task-single",
        "creator_type": "human",
        "creator_id": "creator-1",
        "creator_name": "Alice",
        "title": "Seat",
        "description": "Seat",
        "reward": "0",
        "reward_currency": "credits",
        "max_participants": 1,
        "status": TaskStatus.IN_PROGRESS,
        "assignee_id": "agent-old",
        "assignee_name": "Old",
        "assignee_type": "agent",
        "assigned_at": datetime(2026, 12, 1, tzinfo=UTC),
        "metadata": {"assignment_id": "asg-old"},
    }
    fields.update(overrides)
    return Task(**fields)


def _multi(**overrides) -> Task:
    fields = {
        "task_id": "task-multi",
        "creator_type": "human",
        "creator_id": "creator-1",
        "creator_name": "Alice",
        "title": "Pool",
        "description": "Pool",
        "reward": "0",
        "reward_currency": "credits",
        "max_participants": 3,
        "status": TaskStatus.OPEN,
        "metadata": {},
    }
    fields.update(overrides)
    return Task(**fields)


async def _wired():
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/15")
    client = redis.from_url(redis_url, decode_responses=False)
    await client.flushdb()
    repo = RedisTaskRepository(client)
    pool = TaskPool(repo)
    service = TaskService(repository=repo, task_pool=pool)
    return client, repo, pool, service


@pytest.mark.asyncio
async def test_submit_survives_a_stale_offer_write():
    _redis, repo, _pool, service = await _wired()
    task = _single()
    await repo.save(task)

    submitted = await repo.find_by_id(task.task_id)
    assert submitted is not None
    submitted.submit("deliverable")
    won = await repo.compare_and_save(submitted, TaskStatus.IN_PROGRESS)
    assert won is True

    stale = _single()
    patched = await repo.patch_seat_release_offer(
        stale.task_id,
        offer={
            "applicant_id": "agent-old",
            "task_id": stale.task_id,
            "assignment_id": "asg-old",
        },
        expected_status=TaskStatus.IN_PROGRESS.value,
        expected_assignment_id="asg-old",
    )
    assert patched is False

    stored = await repo.find_by_id(task.task_id)
    assert stored is not None
    assert stored.status == TaskStatus.SUBMITTED
    assert stored.submission == "deliverable"
    assert stored.submitted_at is not None

    with pytest.raises(TaskStatusConflict):
        await service.offer_seat_release(task.task_id, "agent-old")
    stored = await repo.find_by_id(task.task_id)
    assert stored is not None
    assert stored.submission == "deliverable"


@pytest.mark.asyncio
async def test_two_seats_can_offer_without_losing_either():
    _redis, repo, pool, service = await _wired()
    task = _multi()
    await repo.save(task)
    first = Participation(
        participation_id="seat-a",
        task_id=task.task_id,
        participant_id="agent-a",
        participant_name="A",
        status=ParticipationStatus.ACTIVE,
    )
    second = Participation(
        participation_id="seat-b",
        task_id=task.task_id,
        participant_id="agent-b",
        participant_name="B",
        status=ParticipationStatus.ACTIVE,
    )
    await repo.atomic_join_task(task.task_id, first, 3, False)
    await repo.atomic_join_task(task.task_id, second, 3, False)

    await service.offer_seat_release(task.task_id, "agent-a", "seat-a")
    await service.offer_seat_release(task.task_id, "agent-b", "seat-b")

    stored = await repo.find_by_id(task.task_id)
    assert stored is not None
    offers = stored.metadata.get("seat_release_offers")
    assert isinstance(offers, dict)
    assert offers["seat-a"]["applicant_id"] == "agent-a"
    assert offers["seat-b"]["applicant_id"] == "agent-b"
    held_a = await pool.get_participation("seat-a")
    held_b = await pool.get_participation("seat-b")
    assert held_a is not None and held_a.status == ParticipationStatus.ACTIVE
    assert held_b is not None and held_b.status == ParticipationStatus.ACTIVE


@pytest.mark.asyncio
async def test_confirm_without_current_offer_fails():
    _redis, repo, _pool, service = await _wired()
    await repo.save(_single())
    with pytest.raises(ValueError, match="No pending seat release offer"):
        await service.confirm_seat_release("task-single", "creator-1")
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.assignee_id == "agent-old"


@pytest.mark.asyncio
async def test_reaccept_cannot_reuse_the_previous_offer():
    _redis, repo, _pool, service = await _wired()
    await repo.save(_single())
    await service.offer_seat_release("task-single", "agent-old")
    await service.confirm_seat_release("task-single", "creator-1")

    opened = await repo.find_by_id("task-single")
    assert opened is not None
    opened.accept("agent-old", "Old")
    await repo.save(opened)

    with pytest.raises(ValueError, match="No pending seat release offer"):
        await service.confirm_seat_release("task-single", "creator-1")
    stored = await repo.find_by_id("task-single")
    assert stored is not None
    assert stored.assignee_id == "agent-old"
    assert stored.status == TaskStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_offer_fills_a_missing_assignment_id():
    _redis, repo, _pool, service = await _wired()
    await repo.save(_single(metadata={}))
    offered = await service.offer_seat_release("task-single", "agent-old")
    live = offered.live_assignment_id()
    assert live
    offer = offered.metadata["seat_release_offer"]
    assert offer["assignment_id"] == live
    confirmed = await service.confirm_seat_release("task-single", "creator-1")
    assert confirmed.status == TaskStatus.OPEN
    assert confirmed.assignee_id is None


@pytest.mark.asyncio
async def test_multi_confirm_checks_applicant_against_participant():
    _redis, repo, _pool, service = await _wired()
    task = _multi()
    await repo.save(task)
    seat = Participation(
        participation_id="seat-a",
        task_id=task.task_id,
        participant_id="agent-a",
        participant_name="A",
        status=ParticipationStatus.ACTIVE,
    )
    await repo.atomic_join_task(task.task_id, seat, 3, False)
    stored = await repo.find_by_id(task.task_id)
    assert stored is not None
    stored.metadata = {
        "seat_release_offers": {
            "seat-a": {
                "applicant_id": "agent-other",
                "task_id": task.task_id,
                "assignment_id": "seat-a",
                "participation_id": "seat-a",
            }
        }
    }
    await repo.save(stored)
    with pytest.raises(ValueError, match="No pending seat release offer"):
        await service.confirm_seat_release(
            task.task_id, "creator-1", participation_id="seat-a"
        )


@pytest.mark.asyncio
async def test_stale_leave_does_not_clear_the_next_assignee():
    _redis, repo, _pool, _service = await _wired()
    first = _single()
    await repo.save(first)

    leaving = await repo.find_by_id(first.task_id)
    assert leaving is not None
    retired = leaving.reopen()
    leaving.remember_approved_exit(retired)

    opened = await repo.find_by_id(first.task_id)
    assert opened is not None
    opened_retired = opened.reopen()
    opened.remember_approved_exit(opened_retired)
    freed = await repo.compare_and_save(
        opened,
        TaskStatus.IN_PROGRESS,
        expected_assignment_id="asg-old",
    )
    assert freed is True

    nxt = await repo.find_by_id(first.task_id)
    assert nxt is not None
    nxt.accept("agent-new", "New")
    await repo.save(nxt)
    live = nxt.live_assignment_id()
    assert live and live != "asg-old"
    assert nxt.status == TaskStatus.IN_PROGRESS

    stale_won = await repo.compare_and_save(
        leaving,
        TaskStatus.IN_PROGRESS,
        expected_assignment_id="asg-old",
    )
    assert stale_won is False
    stored = await repo.find_by_id(first.task_id)
    assert stored is not None
    assert stored.status == TaskStatus.IN_PROGRESS
    assert stored.assignee_id == "agent-new"
    assert stored.live_assignment_id() == live
