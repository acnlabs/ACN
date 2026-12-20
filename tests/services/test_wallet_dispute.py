"""ADR-0017 Decision 16: wallet disputes on ledger_entries.wallet_dispute.

The reconciliation job calls ``open_dispute(entry_id, channel, reason)``.
A disputed settlement uses that same method. Hang state is ``suspended``,
which is neither success nor failure, until close unfreezes the entries.
Payment tasks keep only a reference. Host tasks are not created.
"""

from __future__ import annotations

import asyncio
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
    LedgerInvariantError,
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
from acn.services.ledger_service import LedgerService
from acn.services.wallet_dispute import (
    ENTRY_RELEASED,
    ENTRY_SUSPENDED,
    ESCROW_ACCOUNT_RETURN,
    LEDGER_FAILURE_STATUS,
    LEDGER_SUCCESS_STATUS,
    WALLET_DISPUTE_REF_KIND,
    DisputeSource,
    LedgerEntryPaymentTasks,
    LedgerRepositorySuspension,
    WalletDisputeError,
    WalletDisputeRecord,
    dispute_host_id,
    wallet_dispute_service_for_manager,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_SUCCESS_OR_FAILURE = frozenset(
    {LEDGER_SUCCESS_STATUS, LEDGER_FAILURE_STATUS, "success", "failure"}
)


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


async def _ledger_row(
    repo: InMemoryLedgerRepository,
    entry_id: str,
    *,
    channel: LedgerChannel = LedgerChannel.STRIPE,
    payment_task_id: str | None = None,
    status: LedgerEntryStatus = LedgerEntryStatus.AWAITING_RECEIPT,
    direction: LedgerDirection = LedgerDirection.DEBIT,
    amount_unit: str | None = None,
) -> LedgerEntry:
    row = LedgerEntry(
        idempotency_key=entry_id,
        channel=channel,
        direction=direction,
        amount="10",
        status=status,
        payment_task_id=payment_task_id,
        amount_unit=amount_unit,
    )
    await repo.insert(row)
    return row


def _service(
    manager: PaymentTaskManager,
    repo: InMemoryLedgerRepository,
):
    return wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),
        ledger=repo,
    )


def _assert_hang_is_open(state: str) -> None:
    assert state == ENTRY_SUSPENDED
    assert state not in _SUCCESS_OR_FAILURE


def _assert_reference_only(dispute: dict | None, entry_id: str) -> None:
    assert dispute is not None
    assert dispute["kind"] == WALLET_DISPUTE_REF_KIND
    assert entry_id in dispute["ledger_entry_ids"]
    assert "reason" not in dispute
    assert "channel_result" not in dispute
    assert "suspended_from" not in dispute


def _legacy_body(
    *,
    dispute_id: str,
    payment_task_id: str,
    entry_ids: list[str],
    status: str = "open",
    channel: str = "stripe",
) -> dict:
    record = WalletDisputeRecord(
        dispute_id=dispute_id,
        payment_task_id=payment_task_id,
        status=status,  # type: ignore[arg-type]
        source=DisputeSource.RECONCILIATION_MISMATCH,
        channel=channel,  # type: ignore[arg-type]
        reason="amount_mismatch",
        suspended_entry_ids=entry_ids,
        suspended_from=dict.fromkeys(entry_ids, LedgerEntryStatus.AWAITING_RECEIPT.value),
        entry_suspension=ENTRY_SUSPENDED if status == "open" else ENTRY_RELEASED,
        ledger_suspension_applied=status == "open",
        opened_at=_NOW,
        closed_at=_NOW if status == "closed" else None,
    )
    return record.model_dump(mode="json")


def _receipt(
    entry_id: str,
    *,
    channel: LedgerChannel = LedgerChannel.STRIPE,
) -> ChannelReceipt:
    return ChannelReceipt(
        idempotency_key=entry_id,
        channel=channel,
        direction=LedgerDirection.DEBIT,
        amount="10",
        channel_succeeded=True,
    )


async def test_reconciliation_mismatch_writes_ledger_dispute() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="reconcile me",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-9", payment_task_id=task.task_id)
    service = _service(manager, repo)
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
    _assert_reference_only(saved.dispute, "le-9")
    stored = await repo.get_by_idempotency_key("le-9")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUSPENDED
    dispute = stored.wallet_dispute
    assert dispute is not None
    assert dispute["kind"] == "wallet_ledger"
    assert dispute["source"] == DisputeSource.RECONCILIATION_MISMATCH.value
    assert dispute["status"] == "open"
    assert dispute["channel"] == "stripe"
    assert dispute["reason"] == "amount_mismatch"
    assert dispute["suspended_entry_ids"] == ["le-9"]
    _assert_hang_is_open(dispute["entry_suspension"])
    assert dispute["status"] not in _SUCCESS_OR_FAILURE

    other = _service(manager, repo)
    tracked = await other.get_dispute(task.task_id)
    assert tracked is not None
    assert tracked.dispute_id == dispute["dispute_id"]
    assert tracked.status == "open"
    _assert_hang_is_open(tracked.entry_suspension)


async def test_disputed_settlement_writes_ledger_dispute() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="settled work",
        status=PaymentTaskStatus.PAYMENT_RELEASED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(
        repo,
        "le-settle",
        channel=LedgerChannel.PAYPAL,
        payment_task_id=task.task_id,
    )
    service = _service(manager, repo)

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
    _assert_reference_only(saved.dispute, "le-settle")
    stored = await repo.get_by_idempotency_key("le-settle")
    assert stored is not None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["source"] == DisputeSource.DISPUTED_SETTLEMENT.value
    assert stored.wallet_dispute["channel"] == "paypal"
    assert stored.wallet_dispute["suspended_entry_ids"] == ["le-settle"]
    assert stored.wallet_dispute["status"] == "open"
    _assert_hang_is_open(stored.wallet_dispute["entry_suspension"])
    assert stored.status is LedgerEntryStatus.SUSPENDED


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
    repo = InMemoryLedgerRepository()
    ledger_channel = LedgerChannel(channel)
    await _ledger_row(
        repo,
        "le-ext",
        channel=ledger_channel,
        payment_task_id=task.task_id,
    )
    service = _service(manager, repo)
    await service.open_dispute(
        "le-ext",
        channel,
        "buyer disputed the settlement",
        source=DisputeSource.DISPUTED_SETTLEMENT,
        payment_task_id=task.task_id,
    )
    hung = await repo.get_by_idempotency_key("le-ext")
    assert hung is not None
    assert hung.status is LedgerEntryStatus.SUSPENDED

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
    restored = await repo.get_by_idempotency_key("le-ext")
    assert restored is not None
    assert restored.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert restored.wallet_dispute is not None
    assert restored.wallet_dispute["status"] == "closed"
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_RELEASED
    _assert_reference_only(saved.dispute, "le-ext")


async def test_backend_credits_close_can_return_to_escrow_account() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="credits settlement",
        status=PaymentTaskStatus.PAYMENT_RELEASED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(
        repo,
        "le-credits",
        channel=LedgerChannel.BACKEND_CREDITS,
        payment_task_id=task.task_id,
        direction=LedgerDirection.CREDIT,
        amount_unit="credits",
    )
    service = _service(manager, repo)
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
    restored = await repo.get_by_idempotency_key("le-credits")
    assert restored is not None
    assert restored.status is LedgerEntryStatus.AWAITING_RECEIPT


async def test_without_ledger_refuses_and_does_not_write_redis_body() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="no ledger column yet",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    service = wallet_dispute_service_for_manager(manager)

    with pytest.raises(WalletDisputeError, match="durable ledger"):
        await service.open_dispute(
            "le-note",
            "stripe",
            "amount_mismatch",
            payment_task_id=task.task_id,
        )

    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.dispute is None
    assert await manager.get_task(dispute_host_id("le-note")) is None
    with pytest.raises(WalletDisputeError, match="durable ledger"):
        await service.get_dispute(task.task_id)
    with pytest.raises(WalletDisputeError, match="durable ledger"):
        await service.close_dispute(
            task.task_id,
            reported_outcome="refunded",
            funds_reversed=True,
        )


async def test_ledger_status_suspends_then_restores_pending() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="ledger row",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-ledger", payment_task_id=task.task_id)
    service = _service(manager, repo)

    await service.open_dispute("le-ledger", "stripe", "amount_mismatch")

    hung = await repo.get_by_idempotency_key("le-ledger")
    assert hung is not None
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
    _assert_reference_only(saved.dispute, "le-ledger")
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED

    closed = await service.close_dispute(
        task.task_id,
        reported_outcome="钱回托管实户",
        funds_reversed=True,
    )
    restored = await repo.get_by_idempotency_key("le-ledger")
    assert restored is not None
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


async def test_credits_mismatch_opens_on_the_entry_without_a_host() -> None:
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
    service = _service(manager, repo)

    await service.open_dispute("credits-host", "backend_credits", "amount_mismatch")

    host_id = dispute_host_id("credits-host")
    assert await manager.get_task(host_id) is None
    stored = await repo.get_by_idempotency_key("credits-host")
    assert stored is not None
    assert stored.payment_task_id is None
    assert stored.status is LedgerEntryStatus.SUSPENDED
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "open"
    assert stored.wallet_dispute["suspended_entry_ids"] == ["credits-host"]

    opened = await service.get_dispute("credits-host")
    assert opened is not None
    assert opened.payment_task_id is None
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
    assert await manager.get_task(host_id) is None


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
    service = _service(manager, repo)

    await service.open_dispute("credits-real", "backend_credits", "amount_mismatch")

    saved = await manager.get_task(task.task_id)
    assert saved is not None
    _assert_reference_only(saved.dispute, "credits-real")
    assert await manager.get_task(dispute_host_id("credits-real")) is None
    stored = await repo.get_by_idempotency_key("credits-real")
    assert stored is not None
    assert stored.payment_task_id == task.task_id
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "open"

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
    service = _service(manager, repo)

    await service.open_dispute("credits-legacy", "backend_credits", "amount_mismatch")

    assert await manager.get_task(dispute_host_id("credits-legacy")) is None
    stored = await repo.get_by_idempotency_key("credits-legacy")
    assert stored is not None
    assert stored.wallet_dispute is not None
    opened = await service.get_dispute("credits-legacy")
    assert opened is not None
    assert opened.payment_task_id is None
    assert opened.dispute_id == stored.wallet_dispute["dispute_id"]


async def test_closed_dispute_cannot_be_reopened() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-close")
    service = _service(manager, repo)
    await service.open_dispute("le-close", "stripe", "amount_mismatch")
    closed = await service.close_dispute(
        entry_id="le-close",
        reported_outcome="refunded",
        funds_reversed=True,
    )
    row = await repo.get_by_idempotency_key("le-close")
    assert row is not None
    row.wallet_dispute = {
        **(row.wallet_dispute or {}),
        "status": "open",
        "closed_at": None,
        "channel_result": None,
        "entry_suspension": ENTRY_SUSPENDED,
    }
    with pytest.raises(LedgerInvariantError, match="cannot be reopened"):
        await repo.write_wallet_dispute(row)
    kept = await repo.get_by_idempotency_key("le-close")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["dispute_id"] == closed.dispute_id


async def test_open_dispute_can_still_be_saved_and_updated() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-open-save")
    service = _service(manager, repo)
    await service.open_dispute("le-open-save", "stripe", "amount_mismatch")

    row = await repo.get_by_idempotency_key("le-open-save")
    assert row is not None
    assert row.wallet_dispute is not None
    assert row.wallet_dispute["status"] == "open"
    row.wallet_dispute = {**row.wallet_dispute, "reason": "updated_mismatch"}
    await repo.save(row)

    stored = await repo.get_by_idempotency_key("le-open-save")
    assert stored is not None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "open"
    assert stored.wallet_dispute["reason"] == "updated_mismatch"
    opened = await service.get_dispute(entry_id="le-open-save")
    assert opened is not None
    assert opened.status == "open"
    assert opened.reason == "updated_mismatch"


async def test_closed_dispute_save_cannot_reopen_or_overwrite() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-closed-save")
    service = _service(manager, repo)
    await service.open_dispute("le-closed-save", "stripe", "amount_mismatch")
    closed = await service.close_dispute(
        entry_id="le-closed-save",
        reported_outcome="refunded",
        funds_reversed=True,
    )

    stale = await repo.get_by_idempotency_key("le-closed-save")
    assert stale is not None
    stale.wallet_dispute = {
        **(stale.wallet_dispute or {}),
        "status": "open",
        "closed_at": None,
        "channel_result": None,
        "entry_suspension": ENTRY_SUSPENDED,
        "reason": "stale_open_write",
    }
    with pytest.raises(LedgerInvariantError, match="cannot be overwritten"):
        await repo.save(stale)

    kept = await repo.get_by_idempotency_key("le-closed-save")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["dispute_id"] == closed.dispute_id
    assert kept.wallet_dispute["reason"] == "amount_mismatch"
    with pytest.raises(WalletDisputeError, match="closed dispute cannot be reopened"):
        await service.open_dispute("le-closed-save", "stripe", "amount_mismatch")


async def test_closed_dispute_save_allows_same_closed_content() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-closed-rewrite")
    service = _service(manager, repo)
    await service.open_dispute("le-closed-rewrite", "stripe", "amount_mismatch")
    closed = await service.close_dispute(
        entry_id="le-closed-rewrite",
        reported_outcome="refunded",
        funds_reversed=True,
    )

    row = await repo.get_by_idempotency_key("le-closed-rewrite")
    assert row is not None
    assert row.wallet_dispute is not None
    assert row.wallet_dispute["status"] == "closed"
    row.payment_task_id = None
    await repo.save(row)

    stored = await repo.get_by_idempotency_key("le-closed-rewrite")
    assert stored is not None
    assert stored.payment_task_id is None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "closed"
    assert stored.wallet_dispute["dispute_id"] == closed.dispute_id
    assert stored.wallet_dispute == row.wallet_dispute


async def test_concurrent_open_does_not_overwrite_the_first_dispute() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-cas-open")
    first = _service(manager, repo)
    second = _service(manager, repo)

    results = await asyncio.gather(
        first.open_dispute("le-cas-open", "stripe", "first_mismatch"),
        second.open_dispute("le-cas-open", "stripe", "second_mismatch"),
        return_exceptions=True,
    )
    assert all(result is None for result in results)

    stored = await repo.get_by_idempotency_key("le-cas-open")
    assert stored is not None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "open"
    assert stored.wallet_dispute["reason"] in {"first_mismatch", "second_mismatch"}
    opened = await first.get_dispute(entry_id="le-cas-open")
    assert opened is not None
    assert opened.dispute_id == stored.wallet_dispute["dispute_id"]
    assert opened.reason == stored.wallet_dispute["reason"]


async def test_copy_moves_payment_task_and_host_bodies_onto_entries() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="legacy body",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-copy", payment_task_id=task.task_id)
    await repo.insert(
        LedgerEntry(
            idempotency_key="credits-copy",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            amount_unit="credits",
        )
    )
    task.dispute = _legacy_body(
        dispute_id="disp-real",
        payment_task_id=task.task_id,
        entry_ids=["le-copy"],
    )
    await manager._save_task(task)
    host_id = dispute_host_id("credits-copy")
    host = PaymentTask(
        task_id=host_id,
        buyer_agent="ledger-reconciliation",
        seller_agent="ledger-reconciliation",
        task_description="legacy host",
        amount="10",
        status=PaymentTaskStatus.CREATED,
        dispute=_legacy_body(
            dispute_id="disp-host",
            payment_task_id=host_id,
            entry_ids=["credits-copy"],
            channel="backend_credits",
        ),
    )
    await manager._save_task(host)

    service = _service(manager, repo)
    await service.copy_existing_disputes()

    real_row = await repo.get_by_idempotency_key("le-copy")
    host_row = await repo.get_by_idempotency_key("credits-copy")
    assert real_row is not None and real_row.wallet_dispute is not None
    assert real_row.wallet_dispute["dispute_id"] == "disp-real"
    assert host_row is not None and host_row.wallet_dispute is not None
    assert host_row.wallet_dispute["dispute_id"] == "disp-host"
    assert host_row.payment_task_id is None
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    _assert_reference_only(saved.dispute, "le-copy")
    opened = await service.get_dispute(entry_id="credits-copy")
    assert opened is not None
    assert opened.dispute_id == "disp-host"


async def test_copy_close_wins_over_an_open_source() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="close wins",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-win", payment_task_id=task.task_id)
    row = await repo.get_by_idempotency_key("le-win")
    assert row is not None
    row.wallet_dispute = _legacy_body(
        dispute_id="disp-win",
        payment_task_id=task.task_id,
        entry_ids=["le-win"],
        status="closed",
    )
    await repo.save(row)
    task.dispute = _legacy_body(
        dispute_id="disp-win",
        payment_task_id=task.task_id,
        entry_ids=["le-win"],
        status="open",
    )
    await manager._save_task(task)

    service = _service(manager, repo)
    await service.copy_existing_disputes()

    stored = await repo.get_by_idempotency_key("le-win")
    assert stored is not None
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["status"] == "closed"


async def test_copy_keeps_terminal_status_and_writes_the_body() -> None:
    manager = await _manager()
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="credits-done",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            amount_unit="credits",
        )
    )
    done = await repo.get_by_idempotency_key("credits-done")
    assert done is not None
    done.status = LedgerEntryStatus.SUCCEEDED
    await repo.save(done)
    host_id = dispute_host_id("credits-done")
    host = PaymentTask(
        task_id=host_id,
        buyer_agent="ledger-reconciliation",
        seller_agent="ledger-reconciliation",
        task_description="terminal host",
        amount="10",
        status=PaymentTaskStatus.CREATED,
        dispute=_legacy_body(
            dispute_id="disp-done",
            payment_task_id=host_id,
            entry_ids=["credits-done"],
            channel="backend_credits",
        ),
    )
    await manager._save_task(host)
    service = _service(manager, repo)
    await service.copy_existing_disputes()

    stored = await repo.get_by_idempotency_key("credits-done")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUCCEEDED
    assert stored.wallet_dispute is not None
    assert stored.wallet_dispute["dispute_id"] == "disp-done"


async def test_copy_splits_a_multi_entry_dispute() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="two entries",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-a", payment_task_id=task.task_id)
    await _ledger_row(repo, "le-b", payment_task_id=task.task_id)
    task.dispute = _legacy_body(
        dispute_id="disp-multi",
        payment_task_id=task.task_id,
        entry_ids=["le-a", "le-b"],
    )
    await manager._save_task(task)
    service = _service(manager, repo)
    await service.copy_existing_disputes()

    first = await repo.get_by_idempotency_key("le-a")
    second = await repo.get_by_idempotency_key("le-b")
    assert first is not None and first.wallet_dispute is not None
    assert second is not None and second.wallet_dispute is not None
    assert first.wallet_dispute["dispute_id"] == "disp-multi:le-a"
    assert second.wallet_dispute["dispute_id"] == "disp-multi:le-b"
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.dispute is not None
    assert saved.dispute["kind"] == WALLET_DISPUTE_REF_KIND
    assert saved.dispute["ledger_entry_ids"] == ["le-a", "le-b"]
    assert saved.dispute["dispute_ids"] == ["disp-multi:le-a", "disp-multi:le-b"]


async def test_reference_write_failure_fails_open_and_rolls_back() -> None:
    manager = await _manager()
    task = await _seed(
        manager,
        description="ref fail",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    repo = InMemoryLedgerRepository()
    await _ledger_row(repo, "le-ref", payment_task_id=task.task_id)
    service = _service(manager, repo)

    async def _boom(payment_task_id: str, dispute: dict) -> None:
        del payment_task_id, dispute
        raise RuntimeError("redis unavailable")

    service._disputes.write_dispute = _boom  # type: ignore[method-assign]
    with pytest.raises(WalletDisputeError, match="dispute reference"):
        await service.open_dispute(
            "le-ref",
            "stripe",
            "amount_mismatch",
            payment_task_id=task.task_id,
        )
    stored = await repo.get_by_idempotency_key("le-ref")
    assert stored is not None
    assert stored.wallet_dispute is None
    assert stored.status is LedgerEntryStatus.AWAITING_RECEIPT
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.dispute is None
    assert await service.get_dispute(task.task_id) is None
    assert await service.get_dispute(entry_id="le-ref") is None


async def test_park_and_backfill_keep_wallet_dispute() -> None:
    repo = InMemoryLedgerRepository()
    body = _legacy_body(
        dispute_id="disp-keep",
        payment_task_id="pay-keep",
        entry_ids=["le-keep"],
        status="closed",
    )
    await repo.insert(
        LedgerEntry(
            idempotency_key="le-keep",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            amount_unit="credits",
            wallet_dispute=body,
        )
    )
    service = LedgerService(repo)
    receipt = ChannelReceipt(
        idempotency_key="le-keep",
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="10",
        channel_succeeded=True,
        amount_unit="credits",
    )
    await service.note_receipt_arrived(receipt, now=_NOW)
    parked = await repo.get_by_idempotency_key("le-keep")
    assert parked is not None
    assert parked.wallet_dispute is not None
    assert parked.wallet_dispute["dispute_id"] == "disp-keep"
    await service.backfill_from_receipt(receipt, now=_NOW)
    filled = await repo.get_by_idempotency_key("le-keep")
    assert filled is not None
    assert filled.status is LedgerEntryStatus.SUCCEEDED
    assert filled.wallet_dispute is not None
    assert filled.wallet_dispute["dispute_id"] == "disp-keep"

    expire_body = _legacy_body(
        dispute_id="disp-expire",
        payment_task_id="pay-expire",
        entry_ids=["le-expire"],
        status="closed",
        channel="backend_credits",
    )
    await repo.insert(
        LedgerEntry(
            idempotency_key="le-expire",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            amount_unit="credits",
            created_at=_NOW,
            updated_at=_NOW,
            wallet_dispute=expire_body,
        )
    )
    expired = await service.expire_pending(
        now=_NOW,
        deadline=_NOW,
    )
    assert any(row.idempotency_key == "le-expire" for row in expired)
    timed_out = await repo.get_by_idempotency_key("le-expire")
    assert timed_out is not None
    assert timed_out.status is LedgerEntryStatus.FAILED
    assert timed_out.wallet_dispute is not None
    assert timed_out.wallet_dispute["dispute_id"] == "disp-expire"
