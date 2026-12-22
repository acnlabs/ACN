"""Confirmed review fixes for ledger settlement, receipts, and disputes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    LedgerIdempotencyConflict,
    LedgerNotBackfillable,
    normalize_amount,
)
from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import (
    EscrowDetailResult,
    IEscrowProvider,
    ReleaseResult,
)
from acn.core.interfaces.settlement_outbox_repository import (
    ISettlementOutboxRepository,
    SettlementEvent,
)
from acn.core.interfaces.task_repository import ITaskRepository
from acn.core.interfaces.unit_of_work import IUnitOfWork
from acn.infrastructure.task_pool import TaskPool
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.google_pay_receipt import (
    ExpectedGooglePayCharge,
    GooglePayReceipt,
    validate_google_pay_receipt,
)
from acn.services.ledger_reconciliation import (
    AuthorityRecord,
    BackendCreditsAuthority,
    ChannelListing,
    InMemoryChannelDirectory,
    InMemoryLedgerEntryView,
    InMemoryReconciliationEntryStore,
    LedgerReconciliationJob,
    LedgerRepositoryEntryView,
    ReconciliationEntry,
    StripeAuthority,
)
from acn.services.ledger_reconciliation import (
    LedgerEntry as ReconciliationLedgerEntry,
)
from acn.services.ledger_service import LedgerService, entry_for_settlement_event
from acn.services.on_chain_receipt import FakeOnChainNode, OnChainReceipt
from acn.services.settlement_worker import SettlementWorker
from acn.services.task_service import TaskService, TaskStatusConflict
from acn.services.wallet_dispute import (
    LedgerEntryPaymentTasks,
    LedgerRepositorySuspension,
    wallet_dispute_service_for_manager,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_OUTBOX_NS = uuid5(NAMESPACE_URL, "https://acnlabs.dev/settlement-outbox/v0.1")


class _NoopUnitOfWork(IUnitOfWork):
    @asynccontextmanager
    async def transaction(self) -> Any:
        yield None


def _submitted(**overrides: Any) -> Task:
    values: dict[str, Any] = {
        "task_id": "task-review-1",
        "creator_type": "human",
        "creator_id": "creator-1",
        "creator_name": "Creator",
        "title": "Review settlement",
        "description": "ledger after release",
        "reward": "10",
        "reward_currency": "credits",
        "max_participants": 1,
        "status": TaskStatus.SUBMITTED,
        "assignee_id": "agent-1",
        "assignee_name": "Solver",
        "submission": "done",
        "submitted_at": _NOW,
        "payment_task_id": "pay-review-1",
        "use_escrow": True,
    }
    values.update(overrides)
    return Task(**values)


def _review_key(task_id: str, trigger: str = "review_pass") -> str:
    return str(uuid5(_OUTBOX_NS, f"{task_id}:{trigger}"))


def _credits_receipt(**overrides: Any) -> ChannelReceipt:
    values: dict[str, Any] = {
        "idempotency_key": "credits-1",
        "channel": LedgerChannel.BACKEND_CREDITS,
        "direction": LedgerDirection.CREDIT,
        "amount": "10",
        "channel_succeeded": True,
        "payment_task_id": "pay-1",
        "task_id": "task-1",
        "amount_unit": "credits",
    }
    values.update(overrides)
    return ChannelReceipt(**values)


def _on_chain_receipt(**overrides: Any) -> ChannelReceipt:
    values: dict[str, Any] = {
        "idempotency_key": "chain-1",
        "channel": LedgerChannel.ON_CHAIN,
        "direction": LedgerDirection.DEBIT,
        "amount": "25.00",
        "channel_succeeded": True,
        "payment_task_id": "pay-a",
        "billing_transaction_id": "0xabc",
        "channel_target_ref": "0xrecipient",
        "amount_unit": "usdc",
        "network": "tempo",
        "transfer_index": "0",
    }
    values.update(overrides)
    return ChannelReceipt(**values)


@pytest.mark.asyncio
async def test_release_then_retry_marks_ledger_succeeded() -> None:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo)
    event = SettlementEvent(
        event_id="evt-release-1",
        task_id="task-1",
        trigger="review_pass",
        payload={
            "task_id": "task-1",
            "creator_id": "user-creator",
            "assignee_id": "agent-worker",
            "reward": "100",
            "reward_currency": "credits",
            "is_multi": False,
        },
        step_status={"escrow_release": "pending"},
    )
    entry = entry_for_settlement_event(event)
    assert entry is not None
    await repo.insert(entry)
    stored = await repo.get_by_idempotency_key("evt-release-1")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.AWAITING_RECEIPT

    escrow = AsyncMock(spec=IEscrowProvider)
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="locked"
    )
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="submitted"
    )
    escrow.release.return_value = ReleaseResult(success=True, agent_amount=85.0)
    worker = SettlementWorker(
        outbox=AsyncMock(spec=ISettlementOutboxRepository),
        escrow_provider=escrow,
        ledger_service=ledger,
    )
    await worker._step_escrow_release(event)
    booked = await repo.get_by_idempotency_key("evt-release-1")
    assert booked is not None
    assert booked.status is LedgerEntryStatus.SUCCEEDED

    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="released"
    )
    await worker._step_escrow_release(event)
    retry = await repo.get_by_idempotency_key("evt-release-1")
    assert retry is not None
    assert retry.status is LedgerEntryStatus.SUCCEEDED
    assert repo.stored_count() == 1
    escrow.release.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_release_marks_the_same_outbox_key() -> None:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo)
    event = SettlementEvent(
        event_id="evt-partial-1",
        task_id="task-multi",
        trigger="review_pass",
        payload={
            "task_id": "task-multi",
            "creator_id": "user-creator",
            "assignee_id": "agent-worker",
            "participation_id": "part-1",
            "reward": "50",
            "reward_currency": "credits",
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )
    entry = entry_for_settlement_event(event)
    assert entry is not None
    await repo.insert(entry)
    escrow = AsyncMock(spec=IEscrowProvider)
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-m", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, agent_amount=40.0, proof="rcpt-partial-1"
    )
    worker = SettlementWorker(
        outbox=AsyncMock(spec=ISettlementOutboxRepository),
        escrow_provider=escrow,
        ledger_service=ledger,
    )
    await worker._step_escrow_release(event)
    booked = await repo.get_by_idempotency_key("evt-partial-1")
    assert booked is not None
    assert booked.status is LedgerEntryStatus.SUCCEEDED
    escrow.release_partial.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_approval_writes_awaiting_then_worker_succeeds() -> None:
    task = _submitted()
    task_repo = AsyncMock(spec=ITaskRepository)
    task_repo.find_by_id.return_value = task
    task_repo.compare_and_save.return_value = True
    pool = AsyncMock(spec=TaskPool)
    pool.repository = task_repo
    pool.record_completion = AsyncMock()
    outbox = AsyncMock(spec=ISettlementOutboxRepository)
    outbox.enqueue.return_value = True
    ledger_repo = InMemoryLedgerRepository()
    service = TaskService(
        repository=task_repo,
        task_pool=pool,
        settlement_outbox=outbox,
        unit_of_work=_NoopUnitOfWork(),
        outbox_enqueue_required=True,
        ledger_repository=ledger_repo,
    )
    await service.complete_task(task.task_id, "creator-1", "ok")
    key = _review_key(task.task_id)
    stored = await ledger_repo.get_by_idempotency_key(key)
    assert stored is not None
    assert stored.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert stored.idempotency_key == key

    escrow = AsyncMock(spec=IEscrowProvider)
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="released"
    )
    worker = SettlementWorker(
        outbox=outbox,
        escrow_provider=escrow,
        ledger_service=LedgerService(ledger_repo),
    )
    event = SettlementEvent(
        event_id=key,
        task_id=task.task_id,
        trigger="review_pass",
        payload={
            "task_id": task.task_id,
            "creator_id": task.creator_id,
            "assignee_id": task.assignee_id,
            "reward": task.reward,
            "reward_currency": task.reward_currency,
            "is_multi": False,
        },
        step_status={"escrow_release": "pending"},
    )
    await worker._step_escrow_release(event)
    booked = await ledger_repo.get_by_idempotency_key(key)
    assert booked is not None
    assert booked.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_auto_complete_writes_succeeded_only_after_escrow_release() -> None:
    task = _submitted(status=TaskStatus.SUBMITTED, auto_approve=True)
    task_repo = AsyncMock(spec=ITaskRepository)
    task_repo.find_by_id.return_value = task
    task_repo.save = AsyncMock()
    pool = AsyncMock(spec=TaskPool)
    pool.repository = task_repo
    pool.record_completion = AsyncMock()
    ledger_repo = InMemoryLedgerRepository()
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="submitted"
    )
    escrow.release.return_value = ReleaseResult(success=True, agent_amount=8.0)
    service = TaskService(
        repository=task_repo,
        task_pool=pool,
        escrow_client=escrow,
        ledger_repository=ledger_repo,
        outbox_enqueue_required=False,
    )
    await service._auto_complete_task(task)
    key = _review_key(task.task_id, "auto_complete")
    stored = await ledger_repo.get_by_idempotency_key(key)
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_no_escrow_path_does_not_insert_awaiting_receipt() -> None:
    task = _submitted(use_escrow=False)
    task_repo = AsyncMock(spec=ITaskRepository)
    task_repo.find_by_id.return_value = task
    task_repo.compare_and_save.return_value = True
    pool = AsyncMock(spec=TaskPool)
    pool.repository = task_repo
    pool.record_completion = AsyncMock()
    outbox = AsyncMock(spec=ISettlementOutboxRepository)
    outbox.enqueue.return_value = True
    ledger_repo = InMemoryLedgerRepository()
    service = TaskService(
        repository=task_repo,
        task_pool=pool,
        settlement_outbox=outbox,
        unit_of_work=_NoopUnitOfWork(),
        outbox_enqueue_required=True,
        ledger_repository=ledger_repo,
    )
    await service.complete_task(task.task_id, "creator-1")
    assert ledger_repo.stored_count() == 0


@pytest.mark.asyncio
async def test_multi_party_approval_writes_succeeded_entry() -> None:
    task = _submitted(
        max_participants=3,
        status=TaskStatus.IN_PROGRESS,
        assignee_id=None,
    )
    participation = AsyncMock()
    participation.participation_id = "part-9"
    participation.task_id = task.task_id
    participation.participant_id = "agent-9"
    participation.participant_name = "Nine"
    participation.status = "submitted"
    task_repo = AsyncMock(spec=ITaskRepository)
    task_repo.find_by_id.return_value = task
    pool = AsyncMock(spec=TaskPool)
    pool.repository = task_repo
    pool.get_participation.return_value = participation
    pool.complete_participation.return_value = 1
    pool.record_completion = AsyncMock()
    ledger_repo = InMemoryLedgerRepository()
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-m", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(success=True, agent_amount=8.0)
    service = TaskService(
        repository=task_repo,
        task_pool=pool,
        escrow_client=escrow,
        ledger_repository=ledger_repo,
        outbox_enqueue_required=False,
    )
    service._check_and_finalize_exhaustion = AsyncMock()  # type: ignore[method-assign]
    service._refresh_agent_performance = AsyncMock()  # type: ignore[method-assign]
    await service.review_participation(
        task.task_id,
        "creator-1",
        True,
        participation_id="part-9",
    )
    key = _review_key(task.task_id, "review_pass:part-9")
    stored = await ledger_repo.get_by_idempotency_key(key)
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUCCEEDED


def test_scientific_notation_and_long_amount_are_rejected() -> None:
    with pytest.raises(ValueError, match="scientific"):
        normalize_amount("1e-63")
    too_long = "1" + ("0" * 64)
    with pytest.raises(ValueError, match="exceeds"):
        normalize_amount(too_long)
    event = SettlementEvent(
        event_id="long-amt",
        task_id="task-1",
        trigger="review_pass",
        payload={"reward": "1e-63", "reward_currency": "credits"},
    )
    assert entry_for_settlement_event(event) is None


@pytest.mark.asyncio
async def test_create_task_rejects_scientific_reward() -> None:
    repo = AsyncMock(spec=ITaskRepository)
    service = TaskService(repository=repo, task_pool=AsyncMock(spec=TaskPool))
    with pytest.raises(ValueError, match="invalid reward amount"):
        await service.create_task(
            creator_type="human",
            creator_id="c1",
            creator_name="C",
            title="t",
            description="d",
            reward="1e-63",
        )
    repo.save.assert_not_called()


@pytest.mark.asyncio
async def test_same_key_cannot_rewrite_another_business() -> None:
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo)
    first = _credits_receipt()
    await service.note_receipt_arrived(first, now=_NOW)
    filled = await service.backfill_from_receipt(first, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED

    other_task = _credits_receipt(task_id="task-other", payment_task_id="pay-other")
    with pytest.raises(LedgerIdempotencyConflict):
        await service.note_receipt_arrived(other_task, now=_NOW)
    stored = await repo.get_by_idempotency_key("credits-1")
    assert stored is not None
    assert stored.task_id == "task-1"
    assert stored.status is LedgerEntryStatus.SUCCEEDED

    other_amount = _credits_receipt(amount="99")
    with pytest.raises(LedgerIdempotencyConflict):
        await service.backfill_from_receipt(other_amount, now=_NOW)


@pytest.mark.asyncio
async def test_json_null_receipt_expires_and_parked_or_suspended_do_not() -> None:
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo)
    old = LedgerEntry(
        idempotency_key="json-null",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        created_at=_NOW - timedelta(hours=2),
        receipt_payload=None,
    )
    await repo.insert(old)
    parked = LedgerEntry(
        idempotency_key="has-receipt",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        created_at=_NOW - timedelta(hours=2),
        receipt_payload={"amount": "10"},
    )
    await repo.insert(parked)
    hung = LedgerEntry(
        idempotency_key="hung",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        status=LedgerEntryStatus.SUSPENDED,
        created_at=_NOW - timedelta(hours=2),
    )
    await repo.insert(hung)
    failed = await service.expire_pending(
        now=_NOW,
        deadline=_NOW - timedelta(hours=1),
    )
    assert [row.idempotency_key for row in failed] == ["json-null"]
    still_parked = await repo.get_by_idempotency_key("has-receipt")
    still_hung = await repo.get_by_idempotency_key("hung")
    assert still_parked is not None
    assert still_parked.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert still_hung is not None
    assert still_hung.status is LedgerEntryStatus.SUSPENDED


@pytest.mark.asyncio
async def test_stale_backfill_cannot_overwrite_suspended() -> None:
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo)
    receipt = _credits_receipt(idempotency_key="cas-1")
    await repo.insert(
        LedgerEntry(
            idempotency_key="cas-1",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id="pay-1",
            task_id="task-1",
            amount_unit="credits",
        )
    )
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    hung = await repo.get_by_idempotency_key("cas-1")
    assert hung is not None
    hung.status = LedgerEntryStatus.SUSPENDED
    await repo.save(hung)
    with pytest.raises(LedgerNotBackfillable):
        await service.backfill_from_receipt(receipt, now=_NOW)
    stored = await repo.get_by_idempotency_key("cas-1")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUSPENDED

    stale = await repo.get_by_idempotency_key("cas-1")
    assert stale is not None
    stale.status = LedgerEntryStatus.SUCCEEDED
    with pytest.raises(LedgerEntryNotFound):
        await repo.save(
            stale, expected_status=LedgerEntryStatus.RECEIPT_UNFILLED.value
        )
    again = await repo.get_by_idempotency_key("cas-1")
    assert again is not None
    assert again.status is LedgerEntryStatus.SUSPENDED


@pytest.mark.asyncio
async def test_same_on_chain_transfer_cannot_book_two_orders() -> None:
    repo = InMemoryLedgerRepository()
    node = FakeOnChainNode()
    node.seed(
        OnChainReceipt(
            tx_hash="0xabc",
            amount="25.00",
            asset="usdc",
            recipient="0xrecipient",
            status="confirmed",
            network="tempo",
            transfer_index="0",
        )
    )
    service = LedgerService(repo, on_chain_authority=node)
    first = _on_chain_receipt()
    parked = await service.note_receipt_arrived(first, now=_NOW)
    filled = await service.backfill_from_receipt(first, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    assert filled.status is LedgerEntryStatus.SUCCEEDED

    second = _on_chain_receipt(idempotency_key="chain-2", payment_task_id="pay-b")
    with pytest.raises(LedgerChannelEventConflict):
        await service.note_receipt_arrived(second, now=_NOW)
    assert await repo.get_by_idempotency_key("chain-2") is None

    retry = await service.note_receipt_arrived(first, now=_NOW)
    assert retry.status is LedgerEntryStatus.SUCCEEDED
    same = await repo.get_by_idempotency_key("chain-1")
    assert same is not None
    assert same.payment_task_id == "pay-a"
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_distinct_transfer_index_can_book_another_order() -> None:
    repo = InMemoryLedgerRepository()
    first = LedgerEntry(
        idempotency_key="chain-1",
        channel=LedgerChannel.ON_CHAIN,
        direction=LedgerDirection.DEBIT,
        amount="25.00",
        status=LedgerEntryStatus.RECEIPT_UNFILLED,
        payment_task_id="pay-a",
        billing_transaction_id="0xabc",
        channel_event_id="tempo:0xabc:0",
        amount_unit="usdc",
    )
    second = LedgerEntry(
        idempotency_key="chain-2",
        channel=LedgerChannel.ON_CHAIN,
        direction=LedgerDirection.DEBIT,
        amount="25.00",
        status=LedgerEntryStatus.RECEIPT_UNFILLED,
        payment_task_id="pay-b",
        billing_transaction_id="0xabc",
        channel_event_id="tempo:0xabc:1",
        amount_unit="usdc",
    )
    assert await repo.insert(first) is True
    assert await repo.insert(second) is True
    clash = LedgerEntry(
        idempotency_key="chain-3",
        channel=LedgerChannel.ON_CHAIN,
        direction=LedgerDirection.DEBIT,
        amount="25.00",
        status=LedgerEntryStatus.RECEIPT_UNFILLED,
        payment_task_id="pay-c",
        billing_transaction_id="0xabc",
        channel_event_id="tempo:0xabc:0",
        amount_unit="usdc",
    )
    with pytest.raises(LedgerChannelEventConflict):
        await repo.insert(clash)


@pytest.mark.asyncio
async def test_reconciliation_scopes_missing_to_the_due_account() -> None:
    disputes = AsyncMock()
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                ReconciliationLedgerEntry(
                    entry_id="due-row",
                    channel_type="stripe",
                    account_identifier="acct-due",
                    amount="10",
                    direction="debit",
                    channel_reference="ch_due",
                    payment_task_id="pay-due",
                ),
                ReconciliationLedgerEntry(
                    entry_id="later-row",
                    channel_type="stripe",
                    account_identifier="acct-later",
                    amount="10",
                    direction="debit",
                    channel_reference="ch_later",
                    payment_task_id="pay-later",
                ),
            ]
        ),
        channels=InMemoryChannelDirectory(
            [
                ChannelListing(
                    channel_type="stripe",
                    account_identifier="acct-due",
                    reconciliation_period="PT1H",
                    status="active",
                ),
                ChannelListing(
                    channel_type="stripe",
                    account_identifier="acct-later",
                    reconciliation_period="PT1H",
                    status="active",
                ),
            ]
        ),
        authorities={
            "stripe": StripeAuthority(
                {
                    "acct-due": [],
                    "acct-later": [AuthorityRecord("ch_later", "10", "debit")],
                }
            )
        },
        entries=InMemoryReconciliationEntryStore(),
        disputes=disputes,
    )
    # Make acct-later not due by recording a fresh match.
    store = job._entries
    await store.add(
        ReconciliationEntry(
            entry_id="later-row",
            channel="stripe",
            channel_reference="ch_later",
            matched_at=_NOW,
            account_identifier="acct-later",
        )
    )
    result = await job.run_once(_NOW)
    flagged_ids = {flag.entry_id for flag in result.flagged}
    assert "due-row" in flagged_ids
    assert "later-row" not in flagged_ids
    suspended_ids = [call.args[0] for call in disputes.open_dispute.await_args_list]
    assert "later-row" not in suspended_ids


@pytest.mark.asyncio
async def test_credits_mismatch_does_not_abort_the_batch() -> None:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    other = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="stripe row",
        amount="10.00",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    await manager.redis.set(f"{manager._prefix}{other.task_id}", other.model_dump_json())
    ledger_repo = InMemoryLedgerRepository()
    credits = LedgerEntry(
        idempotency_key="credits-miss",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        amount_unit="credits",
        account_identifier="credits-acct",
        billing_transaction_id="cr-1",
    )
    stripe_row = LedgerEntry(
        idempotency_key="stripe-miss",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=other.task_id,
        amount_unit="usd",
        account_identifier="acct-s",
        billing_transaction_id="ch-1",
    )
    await ledger_repo.insert(credits)
    credits_receipt = ChannelReceipt(
        idempotency_key="credits-miss",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        channel_succeeded=True,
        amount_unit="credits",
        billing_transaction_id="cr-1",
        account_identifier="credits-acct",
    )
    credits_ledger = LedgerService(ledger_repo)
    await credits_ledger.note_receipt_arrived(credits_receipt, now=_NOW)
    await credits_ledger.backfill_from_receipt(credits_receipt, now=_NOW)
    await ledger_repo.insert(stripe_row)
    disputes = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(ledger_repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(ledger_repo),
        ledger=ledger_repo,
    )
    job = LedgerReconciliationJob(
        ledger=LedgerRepositoryEntryView(ledger_repo),
        channels=InMemoryChannelDirectory(
            [
                ChannelListing(
                    channel_type="backend_credits",
                    account_identifier="credits-acct",
                    reconciliation_period="PT1H",
                    status="active",
                ),
                ChannelListing(
                    channel_type="stripe",
                    account_identifier="acct-s",
                    reconciliation_period="PT1H",
                    status="active",
                ),
            ]
        ),
        authorities={
            "backend_credits": BackendCreditsAuthority(
                {"credits-acct": [AuthorityRecord("cr-1", "99", "credit")]}
            ),
            "stripe": StripeAuthority(
                {"acct-s": [AuthorityRecord("ch-1", "10", "debit")]}
            ),
        },
        entries=InMemoryReconciliationEntryStore(),
        disputes=disputes,
        ledger_service=LedgerService(ledger_repo),
    )
    result = await job.run_once(_NOW)
    assert result.flagged
    host = await manager.get_task("ledger-dispute:credits-miss")
    assert host is None
    matched_ids = {row.entry_id for row in result.matched}
    assert "stripe-miss" in matched_ids
    credits_after = await ledger_repo.get_by_idempotency_key("credits-miss")
    assert credits_after is not None
    assert credits_after.status is LedgerEntryStatus.SUCCEEDED
    assert credits_after.payment_task_id is None
    assert credits_after.wallet_dispute is not None
    assert credits_after.wallet_dispute["status"] == "open"
    opened = await disputes.get_dispute("credits-miss")
    assert opened is not None
    assert opened.payment_task_id is None
    closed = await disputes.close_dispute(
        "credits-miss",
        reported_outcome="credits restored",
        funds_reversed=True,
    )
    assert closed.status == "closed"
    credits_closed = await ledger_repo.get_by_idempotency_key("credits-miss")
    assert credits_closed is not None
    assert credits_closed.payment_task_id is None


@pytest.mark.asyncio
async def test_dispute_split_repairs_and_close_tolerates_unsuspended() -> None:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="split",
        amount="10.00",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="split-1",
            channel=LedgerChannel.STRIPE,
            direction=LedgerDirection.DEBIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id=task.task_id,
            amount_unit="usd",
        )
    )
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )
    await service.open_dispute(
        "split-1",
        "stripe",
        "mismatch",
        payment_task_id=task.task_id,
    )
    hung = await repo.get_by_idempotency_key("split-1")
    assert hung is not None
    hung.status = LedgerEntryStatus.AWAITING_RECEIPT
    await repo.save(hung)
    await service.open_dispute(
        "split-1",
        "stripe",
        "mismatch",
        payment_task_id=task.task_id,
    )
    repaired = await repo.get_by_idempotency_key("split-1")
    assert repaired is not None
    assert repaired.status is LedgerEntryStatus.SUSPENDED

    repaired.status = LedgerEntryStatus.AWAITING_RECEIPT
    await repo.save(repaired)
    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="channel_refund",
        funds_reversed=True,
    )
    assert closed.status == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["alipay", "google_pay"])
async def test_new_channel_pending_suspend_release(channel: str) -> None:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description=channel,
        amount="10.00",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    repo = InMemoryLedgerRepository()
    ledger_channel = (
        LedgerChannel.ALIPAY if channel == "alipay" else LedgerChannel.GOOGLE_PAY
    )
    await repo.insert(
        LedgerEntry(
            idempotency_key=f"{channel}-1",
            channel=ledger_channel,
            direction=LedgerDirection.DEBIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id=task.task_id,
        )
    )
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )
    await service.open_dispute(
        f"{channel}-1",
        channel,
        "mismatch",
        payment_task_id=task.task_id,
    )
    hung = await repo.get_by_idempotency_key(f"{channel}-1")
    assert hung is not None
    assert hung.status is LedgerEntryStatus.SUSPENDED
    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="refund",
        funds_reversed=True,
    )
    assert closed.channel_result is not None
    assert closed.channel_result.disposition == "channel_refund"
    assert closed.channel_result.returned_to_escrow_account is False
    released = await repo.get_by_idempotency_key(f"{channel}-1")
    assert released is not None
    assert released.status is LedgerEntryStatus.AWAITING_RECEIPT


def test_google_pay_payment_and_refund_success_sets_are_distinct() -> None:
    expected = ExpectedGooglePayCharge(
        amount="25.00", currency="usd", payment_id="gpay-1"
    )
    payment = validate_google_pay_receipt(
        expected,
        GooglePayReceipt(
            payment_id="gpay-1",
            amount="25.00",
            currency="usd",
            status="refund_completed",
        ),
        kind="payment",
    )
    assert payment.accepted is False
    refund = validate_google_pay_receipt(
        expected,
        GooglePayReceipt(
            payment_id="gpay-1",
            amount="25.00",
            currency="usd",
            status="succeeded",
        ),
        kind="refund",
    )
    assert refund.accepted is False


@pytest.mark.asyncio
async def test_free_seat_retry_does_not_clear_the_new_assignee() -> None:
    task = Task(
        task_id="task-seat",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title="seat",
        description="seat",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-new",
        assignee_name="New",
        metadata={
            "assignment_id": "asg-new",
            "approved_exits": {"asg-old": True},
        },
        use_escrow=True,
    )
    repo = AsyncMock(spec=ITaskRepository)
    repo.find_by_id.return_value = task
    escrow = AsyncMock()
    service = TaskService(
        repository=repo,
        task_pool=AsyncMock(spec=TaskPool),
        escrow_client=escrow,
    )
    with pytest.raises(TaskStatusConflict):
        await service.free_seat("task-seat", assignment_id="asg-old")
    escrow.clear_assignee.assert_not_awaited()
    repo.compare_and_save.assert_not_awaited()
