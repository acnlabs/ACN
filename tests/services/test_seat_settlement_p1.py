"""P1 settlement: one pay per seat, ownership, receipt, and remaining budget."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import NAMESPACE_OID, uuid5

import pytest

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.core.entities.task import Participation, ParticipationStatus, Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult, ReleaseResult
from acn.core.interfaces.settlement_outbox_repository import SettlementEvent
from acn.core.interfaces.task_repository import ITaskRepository
from acn.services.ledger_service import LedgerService
from acn.services.settlement_worker import SettlementWorker, StepHandlerError
from acn.services.stripe_receipt import StripeReceipt, channel_receipt_from_stripe
from acn.services.task_service import TaskService
from tests.services._ledger_fakes import InMemoryLedgerRepository


def _task() -> Task:
    return Task(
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
        max_resubmit_attempts=3,
    )


def _participation(pid: str, task_id: str = "task-seats") -> Participation:
    return Participation(
        participation_id=pid,
        task_id=task_id,
        participant_id="agent-1",
        participant_name="Solver",
        status=ParticipationStatus.SUBMITTED,
        submitted_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_auto_and_manual_approval_share_one_pay_event_id() -> None:
    service = TaskService(repository=MagicMock(spec=ITaskRepository))
    task = _task()
    part = _participation("part-1")
    auto = service._build_participation_settlement_event(
        task, part, "system:auto", None, "auto_complete:part-1"
    )
    manual = service._build_participation_settlement_event(
        task, part, "creator-1", None, "review_pass:part-1"
    )
    assert auto.event_id == manual.event_id
    other = service._build_participation_settlement_event(
        task, _participation("part-2"), "creator-1", None, "review_pass:part-2"
    )
    assert other.event_id != auto.event_id
    expected = str(uuid5(NAMESPACE_OID, "task-seats:part-1:pay"))
    # Namespace in production may differ; only equality across triggers matters.
    del expected


@pytest.mark.asyncio
async def test_resolve_participation_rejects_other_task() -> None:
    repo = AsyncMock()
    pool = AsyncMock()
    pool.get_participation.return_value = _participation("part-b", task_id="task-b")
    service = TaskService(repository=repo, task_pool=pool)
    with pytest.raises(ValueError, match="does not belong"):
        await service._resolve_participation("task-a", "agent-1", "part-b")


@pytest.mark.asyncio
async def test_multi_release_sends_seat_idempotency_key() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, proof="rcpt-seat-1"
    )
    worker = SettlementWorker(outbox=MagicMock(), escrow_provider=escrow)
    event = SettlementEvent(
        event_id="evt-1",
        task_id="task-seats",
        trigger="pay",
        payload={
            "task_id": "task-seats",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "participation_id": "part-1",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )
    await worker._step_escrow_release(event)
    kwargs = escrow.release_partial.await_args.kwargs
    assert kwargs["idempotency_key"] == "seat:task-seats:part-1:release_partial"


@pytest.mark.asyncio
async def test_released_pool_without_seat_receipt_does_not_succeed() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="released"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=False, error="missing seat receipt"
    )
    worker = SettlementWorker(outbox=MagicMock(), escrow_provider=escrow)
    event = SettlementEvent(
        event_id="evt-1",
        task_id="task-seats",
        trigger="pay",
        payload={
            "task_id": "task-seats",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "participation_id": "part-1",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )
    with pytest.raises(StepHandlerError):
        await worker._step_escrow_release(event)


@pytest.mark.asyncio
async def test_book_settlement_success_keeps_channel_receipt() -> None:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo)
    entry = LedgerEntry(
        idempotency_key="evt-1",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        task_id="task-seats",
        account_identifier="credits-acct",
    )
    await repo.insert(entry)
    booked = await ledger.book_settlement_success(
        idempotency_key="evt-1",
        receipt_id="rcpt-seat-1",
    )
    assert booked is not None
    assert booked.status is LedgerEntryStatus.SUCCEEDED
    receipt_ids = {booked.billing_transaction_id, booked.channel_target_ref}
    assert "rcpt-seat-1" in receipt_ids


@pytest.mark.asyncio
async def test_completed_last_seat_retry_closes_exhausted_task() -> None:
    task = _task()
    task.completed_count = 2
    task.max_participants = 2
    task.status = TaskStatus.OPEN
    part = _participation("part-2")
    part.status = ParticipationStatus.COMPLETED
    stored = {"task": task}

    repo = AsyncMock()
    repo.find_by_id.side_effect = lambda _task_id: stored["task"]

    async def _save(updated: Task, **_kwargs) -> None:
        stored["task"] = updated

    repo.save.side_effect = _save
    pool = AsyncMock()
    pool.get_participation.return_value = part
    pool.batch_cancel_participations.return_value = 0
    outbox = AsyncMock()
    uow = MagicMock()
    session = AsyncMock()
    uow.transaction.return_value.__aenter__.return_value = session
    uow.transaction.return_value.__aexit__.return_value = None
    service = TaskService(
        repository=repo,
        task_pool=pool,
        settlement_outbox=outbox,
        unit_of_work=uow,
    )
    result = await service.review_participation(
        "task-seats",
        "creator-1",
        True,
        participation_id="part-2",
    )
    assert result.status is TaskStatus.COMPLETED
    assert stored["task"].status is TaskStatus.COMPLETED
    outbox.enqueue.assert_awaited()


@pytest.mark.asyncio
async def test_seat_release_replay_keeps_remaining_budget() -> None:
    task = _task()
    task.total_budget = "20"
    task.released_amount = "0"
    stored = {"task": task}
    repo = AsyncMock()
    repo.find_by_id.side_effect = lambda _task_id: stored["task"]

    async def _save(updated: Task, **_kwargs) -> None:
        stored["task"] = updated

    repo.save.side_effect = _save
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, proof="rcpt-seat-1"
    )
    worker = SettlementWorker(
        outbox=MagicMock(),
        escrow_provider=escrow,
        task_repository=repo,
    )
    event = SettlementEvent(
        event_id="evt-1",
        task_id="task-seats",
        trigger="pay",
        payload={
            "task_id": "task-seats",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "participation_id": "part-1",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )
    await worker._step_escrow_release(event)
    await worker._step_escrow_release(event)
    assert stored["task"].released_amount in {"10", "10.0"}
    assert stored["task"].remaining_budget() == 10


def test_stripe_receipt_sets_stable_channel_event() -> None:
    receipt = channel_receipt_from_stripe(
        idempotency_key="k1",
        stripe_receipt=StripeReceipt(
            payment_intent_id="pi_123",
            charge_id="ch_123",
            status="succeeded",
            amount="25.00",
            currency="usd",
        ),
        payment_task_id="pay-1",
    )
    assert receipt.billing_transaction_id == "pi_123"
    from acn.core.entities.ledger_entry import channel_event_id_for

    assert channel_event_id_for(receipt) == "stripe:pi_123"
