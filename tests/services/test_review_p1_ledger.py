"""P1 ledger and settlement regressions for dispute CAS and saga reuse."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.core.entities.task import Participation, ParticipationStatus, Task, TaskStatus
from acn.core.interfaces.settlement_outbox_repository import ISettlementOutboxRepository
from acn.core.interfaces.task_repository import ITaskRepository
from acn.core.interfaces.unit_of_work import IUnitOfWork
from acn.infrastructure.task_pool import TaskPool
from acn.protocols.ap2.core import PaymentTaskManager
from acn.services.ledger_service import entry_for_settlement_event
from acn.services.task_service import TaskService
from acn.services.wallet_dispute import (
    LedgerEntryPaymentTasks,
    LedgerRepositorySuspension,
    WalletDisputeError,
    wallet_dispute_service_for_manager,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class _NoopUnitOfWork(IUnitOfWork):
    @asynccontextmanager
    async def transaction(self) -> Any:
        yield None


async def _dispute_service(repo: InMemoryLedgerRepository):
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    return wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )


def _awaiting(key: str) -> LedgerEntry:
    return LedgerEntry(
        idempotency_key=key,
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=None,
        account_identifier="acct-1",
    )


@pytest.mark.asyncio
async def test_open_dispute_does_not_revert_a_succeeded_row() -> None:
    repo = InMemoryLedgerRepository()
    await repo.insert(_awaiting("le-race"))
    stale = await repo.get_by_idempotency_key("le-race")
    assert stale is not None
    current = await repo.get_by_idempotency_key("le-race")
    assert current is not None
    receipt = ChannelReceipt(
        idempotency_key="le-race",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        channel_succeeded=True,
        account_identifier="acct-1",
        channel_event_id="stripe:evt-1",
    )
    current.park_receipt(receipt, now=_NOW)
    current.apply_backfill(receipt, now=_NOW)
    await repo.save(current)

    stale.status = LedgerEntryStatus.SUSPENDED
    stale.wallet_dispute = {
        "kind": "wallet_ledger",
        "dispute_id": "disp-stale",
        "status": "open",
        "source": "reconciliation_mismatch",
        "channel": "stripe",
        "reason": "amount_mismatch",
        "suspended_entry_ids": ["le-race"],
        "suspended_from": {"le-race": "awaiting_receipt"},
        "entry_suspension": "suspended",
        "ledger_suspension_applied": True,
        "opened_at": _NOW.isoformat(),
    }
    won = await repo.cas_open_wallet_dispute(
        stale, expected_status=LedgerEntryStatus.AWAITING_RECEIPT.value
    )
    assert won is False
    kept = await repo.get_by_idempotency_key("le-race")
    assert kept is not None
    assert kept.status is LedgerEntryStatus.SUCCEEDED
    assert kept.channel_event_id == "stripe:evt-1"
    assert kept.receipt_payload is not None
    assert kept.wallet_dispute is None


@pytest.mark.asyncio
async def test_open_dispute_on_succeeded_row_keeps_terminal_status() -> None:
    repo = InMemoryLedgerRepository()
    row = _awaiting("le-done")
    await repo.insert(row)
    stored = await repo.get_by_idempotency_key("le-done")
    assert stored is not None
    receipt = ChannelReceipt(
        idempotency_key="le-done",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        channel_succeeded=True,
        channel_event_id="stripe:evt-2",
    )
    stored.park_receipt(receipt, now=_NOW)
    stored.apply_backfill(receipt, now=_NOW)
    await repo.save(stored)
    service = await _dispute_service(repo)
    await service.open_dispute("le-done", "stripe", "late_mismatch")
    kept = await repo.get_by_idempotency_key("le-done")
    assert kept is not None
    assert kept.status is LedgerEntryStatus.SUCCEEDED
    assert kept.channel_event_id == "stripe:evt-2"
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "open"


@pytest.mark.asyncio
async def test_close_dispute_is_once_and_conflict_keeps_audit() -> None:
    repo = InMemoryLedgerRepository()
    await repo.insert(_awaiting("le-close"))
    service = await _dispute_service(repo)
    await service.open_dispute("le-close", "stripe", "amount_mismatch")
    first = await service.close_dispute(
        entry_id="le-close",
        reported_outcome="refunded",
        funds_reversed=True,
    )
    replay = await service.close_dispute(
        entry_id="le-close",
        reported_outcome="refunded",
        funds_reversed=True,
    )
    assert replay.dispute_id == first.dispute_id
    assert replay.channel_result is not None
    assert replay.channel_result.reported_outcome == "refunded"
    with pytest.raises(WalletDisputeError, match="conflict"):
        await service.close_dispute(
            entry_id="le-close",
            reported_outcome="kept",
            funds_reversed=False,
        )
    stored = await repo.get_by_idempotency_key("le-close")
    assert stored is not None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["channel_result"]["reported_outcome"] == "refunded"
    assert stored.wallet_dispute["channel_result"]["funds_reversed"] is True


@pytest.mark.asyncio
async def test_auto_approve_uses_the_manual_settlement_outbox() -> None:
    task = Task(
        task_id="task-auto",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title="Auto",
        description="Auto",
        reward="10",
        reward_currency="credits",
        status=TaskStatus.SUBMITTED,
        assignee_id="agent-1",
        auto_approve=True,
        use_escrow=True,
        submission="done",
        submitted_at=_NOW,
    )
    repo = AsyncMock(spec=ITaskRepository)
    repo.find_by_id.return_value = task
    repo.compare_and_save.return_value = True
    pool = AsyncMock(spec=TaskPool)
    pool.repository = repo
    pool.record_completion = AsyncMock()
    outbox = AsyncMock(spec=ISettlementOutboxRepository)
    outbox.enqueue.return_value = True
    escrow = AsyncMock()
    escrow.get_by_task.side_effect = AssertionError("inline payout must not run")
    service = TaskService(
        repository=repo,
        task_pool=pool,
        escrow_client=escrow,
        settlement_outbox=outbox,
        unit_of_work=_NoopUnitOfWork(),
        outbox_enqueue_required=True,
    )
    await service.complete_task("task-auto", "system:auto", "Auto-approved on submission")
    outbox.enqueue.assert_awaited()
    event = outbox.enqueue.await_args.args[0]
    assert event.trigger == "review_pass"
    escrow.get_by_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_seat_approve_enqueues_by_participation_id() -> None:
    task = Task(
        task_id="task-multi",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title="Multi",
        description="Multi",
        reward="10",
        reward_currency="credits",
        max_participants=2,
        status=TaskStatus.OPEN,
        use_escrow=True,
    )
    participation = Participation(
        participation_id="part-9",
        task_id="task-multi",
        participant_id="agent-2",
        participant_name="Seat",
        status=ParticipationStatus.SUBMITTED,
        submission="done",
    )
    repo = AsyncMock(spec=ITaskRepository)
    repo.find_by_id.return_value = task
    pool = AsyncMock(spec=TaskPool)
    pool.repository = repo
    pool.get_participation.return_value = participation
    pool.complete_participation.return_value = 1
    pool.record_completion = AsyncMock()
    outbox = AsyncMock(spec=ISettlementOutboxRepository)
    outbox.enqueue.return_value = True
    service = TaskService(
        repository=repo,
        task_pool=pool,
        settlement_outbox=outbox,
        unit_of_work=_NoopUnitOfWork(),
        outbox_enqueue_required=True,
    )
    await service.review_participation(
        "task-multi",
        "creator-1",
        True,
        participation_id="part-9",
    )
    event = outbox.enqueue.await_args.args[0]
    assert event.trigger == "review_pass:part-9"
    assert event.payload["participation_id"] == "part-9"
    pool.complete_participation.assert_awaited_once()

    participation.status = ParticipationStatus.COMPLETED
    await service.review_participation(
        "task-multi",
        "creator-1",
        True,
        participation_id="part-9",
    )
    assert outbox.enqueue.await_count == 2
    pool.complete_participation.assert_awaited_once()


def test_settlement_entry_binds_the_paying_account() -> None:
    from acn.core.interfaces.settlement_outbox_repository import SettlementEvent

    event = SettlementEvent(
        event_id="evt-acct",
        task_id="task-acct",
        trigger="review_pass",
        payload={
            "reward": "10",
            "reward_currency": "credits",
            "creator_id": "creator-1",
            "account_identifier": "creator-1",
        },
    )
    entry = entry_for_settlement_event(event)
    assert entry is not None
    assert entry.account_identifier == "creator-1"
