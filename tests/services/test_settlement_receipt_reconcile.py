"""A successful settlement can be reconciled by its channel receipt.

The escrow release already returns a receipt id. Booking that success
must keep the receipt on the ledger row so a later reconciliation can
match the same account, leave a different account alone, and keep a
row with no account out of every account listing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.core.interfaces.escrow_provider import (
    EscrowDetailResult,
    IEscrowProvider,
    ReleaseResult,
)
from acn.core.interfaces.settlement_outbox_repository import (
    ISettlementOutboxRepository,
    SettlementEvent,
)
from acn.services.ledger_reconciliation import (
    AuthorityRecord,
    BackendCreditsAuthority,
    ChannelListing,
    InMemoryChannelDirectory,
    InMemoryReconciliationEntryStore,
    LedgerReconciliationJob,
    LedgerRepositoryEntryView,
)
from acn.services.ledger_service import LedgerService, entry_for_settlement_event
from acn.services.settlement_worker import SettlementWorker
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
_RECEIPT = "rcpt-settle-1"
_ACCOUNT = "credits-acct"


class _Disputes:
    def __init__(self) -> None:
        self.opened: list[tuple[str, str, str]] = []

    async def open_dispute(self, entry_id: str, channel: str, reason: str) -> None:
        self.opened.append((entry_id, channel, reason))


def _event(*, multi: bool = False) -> SettlementEvent:
    return SettlementEvent(
        event_id="evt-receipt-1",
        task_id="task-receipt",
        trigger="review_pass",
        payload={
            "task_id": "task-receipt",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": multi,
            "account_identifier": _ACCOUNT,
            **({"participation_id": "part-receipt"} if multi else {}),
        },
        step_status={"escrow_release": "pending"},
    )


async def _release(
    *,
    account_identifier: str | None,
    multi: bool = False,
    receipt_id: str = _RECEIPT,
) -> tuple[InMemoryLedgerRepository, str]:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo)
    event = _event(multi=multi)
    if account_identifier is None:
        entry = LedgerEntry(
            idempotency_key=event.event_id,
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            task_id=event.task_id,
        )
    else:
        payload = dict(event.payload)
        payload["account_identifier"] = account_identifier
        event = SettlementEvent(
            event_id=event.event_id,
            task_id=event.task_id,
            trigger=event.trigger,
            payload=payload,
            step_status=event.step_status,
        )
        built = entry_for_settlement_event(event)
        assert built is not None
        assert built.billing_transaction_id is None
        assert built.channel_target_ref is None
        entry = built
    await repo.insert(entry)
    escrow = AsyncMock(spec=IEscrowProvider)
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="in_progress" if multi else "locked",
    )
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="submitted",
    )
    release = ReleaseResult(success=True, agent_amount=10.0, proof=receipt_id)
    if multi:
        escrow.release_partial.return_value = release
    else:
        escrow.release.return_value = release
    worker = SettlementWorker(
        outbox=AsyncMock(spec=ISettlementOutboxRepository),
        escrow_provider=escrow,
        ledger_service=ledger,
        clock=lambda: _NOW,
    )
    await worker._step_escrow_release(event)
    return repo, event.event_id


def _listing(account_identifier: str) -> ChannelListing:
    return ChannelListing(
        channel_type="backend_credits",
        account_identifier=account_identifier,
        reconciliation_period="PT1H",
        status="active",
    )


def _record(reference: str) -> AuthorityRecord:
    return AuthorityRecord(
        channel_reference=reference,
        amount="10",
        direction="credit",
    )


async def _reconcile(
    repo: InMemoryLedgerRepository,
    *,
    listings: list[ChannelListing],
    records_by_account: dict[str, list[AuthorityRecord]],
) -> tuple[object, _Disputes]:
    disputes = _Disputes()
    job = LedgerReconciliationJob(
        ledger=LedgerRepositoryEntryView(repo),
        channels=InMemoryChannelDirectory(listings),
        authorities={"backend_credits": BackendCreditsAuthority(records_by_account)},
        entries=InMemoryReconciliationEntryStore(),
        disputes=disputes,
    )
    return await job.run_once(_NOW), disputes


@pytest.mark.asyncio
async def test_same_account_receipt_reconciles_successful_settlement() -> None:
    repo, event_id = await _release(account_identifier=_ACCOUNT)
    stored = await repo.get_by_idempotency_key(event_id)
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUCCEEDED
    assert _RECEIPT in {stored.billing_transaction_id, stored.channel_target_ref}

    visible = await LedgerRepositoryEntryView(repo).list_entries(
        channel_type="backend_credits",
        account_identifier=_ACCOUNT,
    )
    assert [row.channel_reference for row in visible] == [_RECEIPT]

    result, disputes = await _reconcile(
        repo,
        listings=[_listing(_ACCOUNT)],
        records_by_account={_ACCOUNT: [_record(_RECEIPT)]},
    )
    assert [row.channel_reference for row in result.matched] == [_RECEIPT]
    assert result.flagged == ()
    assert disputes.opened == []


@pytest.mark.asyncio
async def test_receipt_on_another_account_does_not_claim_the_settlement() -> None:
    repo, event_id = await _release(account_identifier=_ACCOUNT)
    result, disputes = await _reconcile(
        repo,
        listings=[_listing(_ACCOUNT), _listing("other-acct")],
        records_by_account={"other-acct": [_record(_RECEIPT)]},
    )
    assert result.matched == ()
    reasons = {(flag.entry_id, flag.reason) for flag in result.flagged}
    assert (event_id, "missing_channel_reference") not in reasons
    assert (event_id, "missing_on_channel") in reasons
    assert ("", f"missing_on_ledger:{_RECEIPT}") in reasons
    assert all(
        entry_id != event_id or reason == "missing_on_channel"
        for entry_id, reason in reasons
    )
    assert all(
        entry_id != event_id or channel == "backend_credits"
        for entry_id, channel, _reason in disputes.opened
    )
    assert ("", "backend_credits", f"missing_on_ledger:{_RECEIPT}") not in disputes.opened


@pytest.mark.asyncio
async def test_settlement_without_account_keeps_receipt_out_of_account_listings() -> None:
    repo, event_id = await _release(account_identifier=None)
    stored = await repo.get_by_idempotency_key(event_id)
    assert stored is not None
    assert stored.account_identifier is None
    assert _RECEIPT in {stored.billing_transaction_id, stored.channel_target_ref}
    assert (
        await LedgerRepositoryEntryView(repo).list_entries(
            channel_type="backend_credits",
            account_identifier=_ACCOUNT,
        )
        == ()
    )

    result, disputes = await _reconcile(
        repo,
        listings=[_listing(_ACCOUNT)],
        records_by_account={_ACCOUNT: [_record(_RECEIPT)]},
    )
    assert result.matched == ()
    assert [(flag.entry_id, flag.reason) for flag in result.flagged] == [
        ("", f"missing_on_ledger:{_RECEIPT}")
    ]
    assert disputes.opened == []


@pytest.mark.asyncio
async def test_partial_release_persists_the_same_receipt_identity() -> None:
    repo, event_id = await _release(account_identifier=_ACCOUNT, multi=True)
    stored = await repo.get_by_idempotency_key(event_id)
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUCCEEDED
    assert stored.billing_transaction_id == _RECEIPT
    assert stored.channel_target_ref == _RECEIPT
