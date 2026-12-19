"""ADR-0017 Decision 16: wallet disputes on PaymentTask.dispute.

The reconciliation job calls ``open_dispute(entry_id, channel, reason)``.
A disputed settlement uses that same method. Hang state is ``suspended``,
which is neither success nor failure, until close unfreezes the entries.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    LedgerNotBackfillable,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_reconciliation import (
    AuthorityRecord,
    ChannelListing,
    InMemoryChannelDirectory,
    InMemoryLedgerEntryView,
    InMemoryReconciliationEntryStore,
    LedgerReconciliationJob,
    StripeAuthority,
)
from acn.services.ledger_reconciliation import (
    LedgerEntry as ReconciliationLedgerEntry,
)
from acn.services.wallet_dispute import (
    ENTRY_RELEASED,
    ENTRY_SUSPENDED,
    ESCROW_ACCOUNT_RETURN,
    LEDGER_FAILURE_STATUS,
    LEDGER_SUCCESS_STATUS,
    DisputeSource,
    LedgerEntryPaymentTasks,
    LedgerRepositorySuspension,
    MappingEntryPaymentTasks,
    dispute_host_id,
    wallet_dispute_service_for_manager,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_SUCCESS_OR_FAILURE = frozenset(
    {LEDGER_SUCCESS_STATUS, LEDGER_FAILURE_STATUS, "success", "failure"}
)


class RecordingLedger:
    """Ledger double. Suspended is stored as its own state."""

    def __init__(self) -> None:
        self.status: dict[str, str] = {}

    async def suspend_entry(self, entry_id: str, *, dispute_id: str) -> str | None:
        del dispute_id
        self.status[entry_id] = ENTRY_SUSPENDED
        return None

    async def release_entry(
        self,
        entry_id: str,
        *,
        dispute_id: str,
        prior_status: str | None = None,
    ) -> None:
        del dispute_id, prior_status
        if self.status.get(entry_id) != ENTRY_SUSPENDED:
            raise RuntimeError(f"{entry_id} is not suspended")
        self.status[entry_id] = ENTRY_RELEASED


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed(
    manager: PaymentTaskManager,
    *,
    description: str,
    status: PaymentTaskStatus,
) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description=description,
        amount="10.00",
        status=status,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _assert_hang_is_open(state: str) -> None:
    assert state == ENTRY_SUSPENDED
    assert state not in _SUCCESS_OR_FAILURE


async def test_reconciliation_mismatch_writes_payment_task_dispute() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="reconcile me",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    ledger = RecordingLedger()
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=ledger,
        entry_payment_tasks=MappingEntryPaymentTasks({"le-9": task.task_id}),
    )
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                ReconciliationLedgerEntry(
                    entry_id="le-9",
                    channel_type="stripe",
                    account_identifier="acct-s",
                    amount="10",
                    direction="out",
                    channel_reference="ch_9",
                )
            ]
        ),
        channels=InMemoryChannelDirectory(
            [
                ChannelListing(
                    channel_type="stripe",
                    account_identifier="acct-s",
                    reconciliation_period="PT1H",
                    status="active",
                )
            ]
        ),
        authorities={"stripe": StripeAuthority({"acct-s": [AuthorityRecord("ch_9", "9", "out")]})},
        entries=InMemoryReconciliationEntryStore(),
        disputes=service,
    )

    await job.run_once(_NOW)

    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED
    assert saved.task_description == "reconcile me"
    dispute = saved.dispute
    assert dispute is not None
    assert dispute["kind"] == "wallet_ledger"
    assert dispute["source"] == DisputeSource.RECONCILIATION_MISMATCH.value
    assert dispute["status"] == "open"
    assert dispute["channel"] == "stripe"
    assert dispute["reason"] == "amount_mismatch"
    assert dispute["suspended_entry_ids"] == ["le-9"]
    _assert_hang_is_open(dispute["entry_suspension"])
    assert dispute["status"] not in _SUCCESS_OR_FAILURE
    _assert_hang_is_open(ledger.status["le-9"])

    other = wallet_dispute_service_for_manager(manager)
    tracked = await other.get_dispute(task.task_id)
    assert tracked is not None
    assert tracked.dispute_id == dispute["dispute_id"]
    assert tracked.status == "open"
    _assert_hang_is_open(tracked.entry_suspension)


async def test_disputed_settlement_writes_payment_task_dispute() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="settled work",
        status=PaymentTaskStatus.PAYMENT_RELEASED,
    )
    ledger = RecordingLedger()
    service = wallet_dispute_service_for_manager(manager, suspension=ledger)

    await service.open_dispute(
        "le-settle",
        "paypal",
        "buyer disputed the settlement",
        source=DisputeSource.DISPUTED_SETTLEMENT,
        payment_task_id=task.task_id,
    )

    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_RELEASED
    dispute = saved.dispute
    assert dispute is not None
    assert dispute["source"] == DisputeSource.DISPUTED_SETTLEMENT.value
    assert dispute["channel"] == "paypal"
    assert dispute["suspended_entry_ids"] == ["le-settle"]
    assert dispute["status"] == "open"
    _assert_hang_is_open(dispute["entry_suspension"])
    _assert_hang_is_open(ledger.status["le-settle"])


@pytest.mark.parametrize(
    ("channel", "expected_disposition"),
    [
        ("stripe", "channel_refund"),
        ("paypal", "channel_refund"),
        ("alipay", "channel_refund"),
        ("google_pay", "channel_refund"),
        ("on_chain", "on_chain_recovery"),
    ],
)
async def test_external_close_unfreezes_without_escrow_return(
    channel: str,
    expected_disposition: str,
) -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description=f"{channel} settlement",
        status=PaymentTaskStatus.PAYMENT_RELEASED,
    )
    ledger = RecordingLedger()
    service = wallet_dispute_service_for_manager(manager, suspension=ledger)
    await service.open_dispute(
        "le-ext",
        channel,
        "buyer disputed the settlement",
        source=DisputeSource.DISPUTED_SETTLEMENT,
        payment_task_id=task.task_id,
    )
    _assert_hang_is_open(ledger.status["le-ext"])

    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="钱回托管实户",
        funds_reversed=True,
    )

    assert closed.status == "closed"
    assert closed.entry_suspension == ENTRY_RELEASED
    assert closed.channel_result is not None
    assert closed.channel_result.returned_to_escrow_account is False
    assert closed.channel_result.disposition == expected_disposition
    assert closed.channel_result.disposition != ESCROW_ACCOUNT_RETURN
    assert "钱回托管实户" not in closed.channel_result.disposition
    assert ledger.status["le-ext"] == ENTRY_RELEASED
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_RELEASED
    assert saved.dispute is not None
    assert saved.dispute["channel_result"]["returned_to_escrow_account"] is False
    assert saved.dispute["entry_suspension"] == ENTRY_RELEASED


async def test_backend_credits_close_can_return_to_escrow_account() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="credits settlement",
        status=PaymentTaskStatus.PAYMENT_RELEASED,
    )
    ledger = RecordingLedger()
    service = wallet_dispute_service_for_manager(manager, suspension=ledger)
    await service.open_dispute(
        "le-credits",
        "backend_credits",
        "buyer disputed the settlement",
        source=DisputeSource.DISPUTED_SETTLEMENT,
        payment_task_id=task.task_id,
    )

    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="钱回托管实户",
        funds_reversed=True,
    )

    assert closed.channel_result is not None
    assert closed.channel_result.disposition == ESCROW_ACCOUNT_RETURN
    assert closed.channel_result.returned_to_escrow_account is True
    assert closed.entry_suspension == ENTRY_RELEASED
    assert ledger.status["le-credits"] == ENTRY_RELEASED


async def test_without_ledger_port_records_entry_ids_then_releases_them() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="no ledger column yet",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    service = wallet_dispute_service_for_manager(manager)

    await service.open_dispute(
        "le-note",
        "stripe",
        "amount_mismatch",
        payment_task_id=task.task_id,
    )

    opened = await service.get_dispute(task.task_id)
    assert opened is not None
    assert opened.suspended_entry_ids == ["le-note"]
    assert opened.ledger_suspension_applied is False
    _assert_hang_is_open(opened.entry_suspension)

    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="refunded",
        funds_reversed=True,
    )
    assert closed.entry_suspension == ENTRY_RELEASED
    assert closed.suspended_entry_ids == ["le-note"]
    assert closed.channel_result is not None
    assert closed.channel_result.disposition == "channel_refund"
    assert closed.channel_result.returned_to_escrow_account is False


class _MemoryLedger:
    """Rows addressed by idempotency key. Not a second dispute store."""

    def __init__(self, entries: list[LedgerEntry]) -> None:
        self.rows = {entry.idempotency_key: entry for entry in entries}

    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: object | None = None,
    ) -> LedgerEntry | None:
        del session
        return self.rows.get(idempotency_key)

    async def save(self, entry: LedgerEntry, *, session: object | None = None) -> None:
        del session
        self.rows[entry.idempotency_key] = entry


def _receipt(entry_id: str) -> ChannelReceipt:
    return ChannelReceipt(
        idempotency_key=entry_id,
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        channel_succeeded=True,
    )


async def test_ledger_status_suspends_then_restores_pending() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="ledger row",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    row = LedgerEntry(
        idempotency_key="le-ledger",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=task.task_id,
    )
    repo = _MemoryLedger([row])
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),  # type: ignore[arg-type]
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),  # type: ignore[arg-type]
    )

    await service.open_dispute("le-ledger", "stripe", "amount_mismatch")

    hung = repo.rows["le-ledger"]
    assert hung.status is LedgerEntryStatus.SUSPENDED
    assert hung.status is not LedgerEntryStatus.SUCCEEDED
    assert hung.status is not LedgerEntryStatus.FAILED
    with pytest.raises(LedgerNotBackfillable):
        hung.apply_backfill(_receipt("le-ledger"), now=_NOW)
    assert hung.status is LedgerEntryStatus.SUSPENDED
    opened = await service.get_dispute(task.task_id)
    assert opened is not None
    assert opened.suspended_entry_ids == ["le-ledger"]
    assert opened.suspended_from["le-ledger"] == LedgerEntryStatus.AWAITING_RECEIPT.value
    _assert_hang_is_open(opened.entry_suspension)
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.dispute is not None
    assert saved.dispute["source"] == "reconciliation_mismatch"
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED

    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="钱回托管实户",
        funds_reversed=True,
    )
    restored = repo.rows["le-ledger"]
    assert restored.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert restored.status is not LedgerEntryStatus.SUCCEEDED
    assert restored.status is not LedgerEntryStatus.FAILED
    assert closed.entry_suspension == ENTRY_RELEASED
    assert closed.channel_result is not None
    assert closed.channel_result.returned_to_escrow_account is False
    assert closed.channel_result.disposition == "channel_refund"


def test_park_receipt_still_fills_pending_and_leaves_a_hang() -> None:
    pending = LedgerEntry(
        idempotency_key="le-park",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
    )
    pending.park_receipt(_receipt("le-park"), now=_NOW)
    assert pending.status is LedgerEntryStatus.RECEIPT_UNFILLED

    hung = LedgerEntry(
        idempotency_key="le-hung",
        channel=LedgerChannel.STRIPE,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
    )
    prior = hung.suspend(now=_NOW)
    hung.park_receipt(_receipt("le-hung"), now=_NOW)
    assert prior == LedgerEntryStatus.AWAITING_RECEIPT.value
    assert hung.status is LedgerEntryStatus.SUSPENDED
    assert hung.receipt_payload is not None
    assert hung.receipt_payload["channel_succeeded"] is True
    hung.release_suspension(prior_status=prior, now=_NOW)
    assert hung.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert hung.receipt_payload is not None
    hung.apply_backfill(_receipt("le-hung"), now=_NOW)
    assert hung.status is LedgerEntryStatus.SUCCEEDED


async def test_credits_mismatch_opens_host_without_writing_payment_task_id() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="credits-host",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            amount_unit="credits",
        )
    )
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )

    await service.open_dispute("credits-host", "backend_credits", "amount_mismatch")

    host_id = dispute_host_id("credits-host")
    host = await manager.get_task(host_id)
    assert host is not None
    assert host.status == PaymentTaskStatus.CREATED
    assert host.dispute is not None
    assert host.dispute["status"] == "open"
    assert host.dispute["suspended_entry_ids"] == ["credits-host"]
    stored = await repo.get_by_idempotency_key("credits-host")
    assert stored is not None
    assert stored.payment_task_id is None
    assert stored.status is LedgerEntryStatus.SUSPENDED

    opened = await service.get_dispute("credits-host")
    assert opened is not None
    assert opened.payment_task_id == host_id
    by_entry = await service.get_dispute(entry_id="credits-host")
    assert by_entry is not None
    assert by_entry.dispute_id == opened.dispute_id

    closed = await service.close_dispute(
        entry_id="credits-host",
        reported_outcome="credits restored",
        funds_reversed=True,
    )
    assert closed.status == "closed"
    restored = await repo.get_by_idempotency_key("credits-host")
    assert restored is not None
    assert restored.payment_task_id is None
    assert restored.status is LedgerEntryStatus.AWAITING_RECEIPT
    host_after = await manager.get_task(host_id)
    assert host_after is not None
    assert host_after.status == PaymentTaskStatus.CREATED


async def test_real_payment_task_id_is_used_instead_of_a_host() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="credits with payment task",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="credits-real",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id=task.task_id,
            amount_unit="credits",
        )
    )
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )

    await service.open_dispute("credits-real", "backend_credits", "amount_mismatch")

    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.dispute is not None
    assert saved.dispute["status"] == "open"
    assert await manager.get_task(dispute_host_id("credits-real")) is None
    stored = await repo.get_by_idempotency_key("credits-real")
    assert stored is not None
    assert stored.payment_task_id == task.task_id

    opened = await service.get_dispute(entry_id="credits-real")
    assert opened is not None
    assert opened.payment_task_id == task.task_id
    closed = await service.close_dispute(
        "credits-real",
        reported_outcome="credits restored",
        funds_reversed=True,
    )
    assert closed.status == "closed"
    after = await repo.get_by_idempotency_key("credits-real")
    assert after is not None
    assert after.payment_task_id == task.task_id


async def test_stored_host_prefix_is_not_treated_as_payment_identity() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="credits-legacy",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id=dispute_host_id("credits-legacy"),
            amount_unit="credits",
        )
    )
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )

    await service.open_dispute("credits-legacy", "backend_credits", "amount_mismatch")

    host = await manager.get_task(dispute_host_id("credits-legacy"))
    assert host is not None
    assert host.dispute is not None
    stored = await repo.get_by_idempotency_key("credits-legacy")
    assert stored is not None
    assert stored.payment_task_id == dispute_host_id("credits-legacy")
    opened = await service.get_dispute("credits-legacy")
    assert opened is not None
    assert opened.payment_task_id == dispute_host_id("credits-legacy")
