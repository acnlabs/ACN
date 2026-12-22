"""Seat completion, count, close, and settlement enqueue share one transaction."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from acn.core.entities.task import Participation, ParticipationStatus, Task, TaskStatus
from acn.core.interfaces.task_repository import ITaskRepository
from acn.services.task_service import TaskService


class _Txn:
    def __init__(self, store: _SeatStore) -> None:
        self.store = store
        self.snapshot: dict[str, Any] | None = None

    async def __aenter__(self) -> object:
        self.snapshot = self.store.snapshot()
        return object()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None and self.snapshot is not None:
            self.store.restore(self.snapshot)
        return None


class _Uow:
    def __init__(self, store: _SeatStore) -> None:
        self.store = store

    def transaction(self) -> _Txn:
        return _Txn(self.store)


class _SeatStore:
    def __init__(self) -> None:
        self.task = Task(
            task_id="task-seats",
            creator_type="human",
            creator_id="creator-1",
            creator_name="Alice",
            title="Seats",
            description="Seats",
            reward="10",
            reward_currency="credits",
            max_participants=2,
            status=TaskStatus.OPEN,
            use_escrow=True,
            total_budget="20",
            released_amount="0",
            completed_count=1,
            active_participants_count=1,
        )
        self.participation = Participation(
            participation_id="part-1",
            task_id="task-seats",
            participant_id="agent-1",
            participant_name="Solver",
            status=ParticipationStatus.SUBMITTED,
            submitted_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        self.events: list[object] = []
        self.completions: set[str] = set()

    def snapshot(self) -> dict[str, Any]:
        return {
            "task": deepcopy(self.task),
            "participation": deepcopy(self.participation),
            "events": list(self.events),
            "completions": set(self.completions),
        }

    def restore(self, snap: dict[str, Any]) -> None:
        self.task = snap["task"]
        self.participation = snap["participation"]
        self.events = snap["events"]
        self.completions = snap["completions"]


def _wired(store: _SeatStore, *, fail_at: str | None) -> TaskService:
    repo = AsyncMock(spec=ITaskRepository)
    pool = AsyncMock()

    committed_task = deepcopy(store.task)

    async def find_by_id(task_id: str, **kwargs):
        if task_id != store.task.task_id:
            return None
        # Reads without the transaction session see the committed snapshot.
        if kwargs.get("session") is None and store.participation.status is (
            ParticipationStatus.COMPLETED
        ) and store.task.status is not TaskStatus.COMPLETED:
            return deepcopy(committed_task)
        return store.task

    async def complete_participation(
        participation_id: str,
        task_id: str,
        reviewer_id: str | None = None,
        notes: str | None = None,
        session: Any | None = None,
    ) -> int:
        del reviewer_id, notes, session
        if fail_at == "complete":
            raise RuntimeError("inject-complete")
        store.participation.status = ParticipationStatus.COMPLETED
        store.task.completed_count += 1
        store.task.active_participants_count = 0
        return store.task.completed_count

    async def record_completion(task_id: str, agent_id: str, session: Any | None = None) -> None:
        del task_id, session
        if fail_at == "count":
            raise RuntimeError("inject-count")
        store.completions.add(agent_id)

    async def batch_cancel(task_id: str, session: Any | None = None) -> int:
        del task_id, session
        if fail_at == "close":
            raise RuntimeError("inject-close")
        return 0

    async def save(task: Task, session: Any | None = None) -> None:
        del session
        store.task = task

    async def reset_active_count(task_id: str) -> None:
        del task_id
        store.task.active_participants_count = 0

    async def enqueue(event, session=None) -> None:
        del session
        if fail_at == "event":
            raise RuntimeError("inject-event")
        store.events.append(event)

    repo.find_by_id.side_effect = find_by_id
    repo.save.side_effect = save
    repo.reset_active_count = AsyncMock(side_effect=reset_active_count)
    repo.atomic_complete_participation.side_effect = complete_participation
    repo.record_completion.side_effect = record_completion
    repo.batch_cancel_participations.side_effect = batch_cancel
    pool.get_participation.side_effect = lambda _pid: store.participation
    pool.complete_participation.side_effect = complete_participation
    pool.record_completion.side_effect = record_completion
    pool.batch_cancel_participations.side_effect = batch_cancel
    outbox = MagicMock()
    outbox.enqueue.side_effect = enqueue
    return TaskService(
        repository=repo,
        task_pool=pool,
        settlement_outbox=outbox,
        unit_of_work=_Uow(store),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["complete", "count", "close", "event"])
async def test_fault_between_seat_steps_leaves_no_partial_close(fail_at: str) -> None:
    store = _SeatStore()
    service = _wired(store, fail_at=fail_at)
    with pytest.raises(RuntimeError, match=f"inject-{fail_at}"):
        await service.review_participation(
            "task-seats",
            "creator-1",
            True,
            participation_id="part-1",
        )
    assert store.participation.status is ParticipationStatus.SUBMITTED
    assert store.task.completed_count == 1
    assert store.task.status is TaskStatus.OPEN
    assert store.events == []
    assert store.completions == set()


@pytest.mark.asyncio
async def test_successful_last_seat_closes_and_enqueues_together() -> None:
    store = _SeatStore()
    service = _wired(store, fail_at=None)
    result = await service.review_participation(
        "task-seats",
        "creator-1",
        True,
        participation_id="part-1",
    )
    assert result.status is TaskStatus.COMPLETED
    assert store.participation.status is ParticipationStatus.COMPLETED
    assert store.task.completed_count == 2
    assert store.task.status is TaskStatus.COMPLETED
    assert store.task.active_participants_count == 0
    assert len(store.events) == 1
    assert "agent-1" in store.completions
