"""Decide whether one order can take another pay or refund.

The check and the booked status are one decision. A second full
payment, or a refund that would pass the paid amount, is not success.
The channel receipt stays on a suspended row so the external event
can be reconciled by hand.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from decimal import Decimal

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    normalize_amount,
)

ONE_GOOGLE_PAY_DEBIT_INDEX = "uq_ledger_entries_one_google_pay_debit"
ORDER_CAP_REASON = "order_amount_exceeded"

_CONSUMING = frozenset(
    {
        LedgerEntryStatus.AWAITING_RECEIPT,
        LedgerEntryStatus.RECEIPT_UNFILLED,
        LedgerEntryStatus.SUCCEEDED,
    }
)
_TERMINAL = frozenset(
    {
        LedgerEntryStatus.SUCCEEDED,
        LedgerEntryStatus.FAILED,
        LedgerEntryStatus.SUSPENDED,
    }
)


def consumed_amount(
    rows: list[LedgerEntry],
    *,
    direction: LedgerDirection,
    exclude_key: str,
) -> Decimal:
    """Sum Google Pay rows that still occupy this order's cap."""
    total = Decimal("0")
    for row in rows:
        if row.idempotency_key == exclude_key:
            continue
        if row.channel is not LedgerChannel.GOOGLE_PAY:
            continue
        if row.direction is not direction:
            continue
        if row.status not in _CONSUMING:
            continue
        total += Decimal(row.amount)
    return total


def fits_order_cap(
    rows: list[LedgerEntry],
    proposal: LedgerEntry,
    *,
    order_amount: str,
) -> bool:
    """True when this receipt can become a successful booking."""
    cap = Decimal(normalize_amount(order_amount))
    offered = Decimal(normalize_amount(proposal.amount))
    if offered <= 0 or offered > cap:
        return False
    already = consumed_amount(
        rows,
        direction=proposal.direction,
        exclude_key=proposal.idempotency_key,
    )
    if proposal.direction is LedgerDirection.DEBIT:
        return already == 0 and offered == cap
    if proposal.direction is LedgerDirection.CREDIT:
        return already + offered <= cap
    return False


def plan_order_booking(
    rows: list[LedgerEntry],
    proposal: LedgerEntry,
    *,
    order_amount: str,
    channel_succeeded: bool,
    now: datetime,
) -> LedgerEntry:
    """Return the row to persist. Terminal replays are unchanged."""
    existing = next(
        (row for row in rows if row.idempotency_key == proposal.idempotency_key),
        None,
    )
    if existing is not None and existing.status in _TERMINAL:
        return deepcopy(existing)
    if not channel_succeeded:
        return _apply_outcome(proposal, channel_succeeded=False, now=now)
    if fits_order_cap(rows, proposal, order_amount=order_amount):
        return _apply_outcome(proposal, channel_succeeded=True, now=now)
    return hold_for_manual_review(proposal, now=now)


def hold_for_manual_review(proposal: LedgerEntry, *, now: datetime) -> LedgerEntry:
    """Keep the channel receipt and open a dispute instead of succeeding."""
    planned = deepcopy(proposal)
    planned.status = LedgerEntryStatus.SUSPENDED
    planned.backfilled_at = None
    planned.failed_at = None
    planned.recovery_intent = None
    planned.updated_at = now
    if planned.receipt_payload is None:
        planned.receipt_payload = _receipt_from_proposal(
            proposal,
            channel_succeeded=True,
        ).to_payload()
    planned.wallet_dispute = _review_dispute(planned, now=now)
    return planned


def _apply_outcome(
    proposal: LedgerEntry,
    *,
    channel_succeeded: bool,
    now: datetime,
) -> LedgerEntry:
    planned = deepcopy(proposal)
    planned.status = LedgerEntryStatus.RECEIPT_UNFILLED
    planned.wallet_dispute = None
    planned.apply_backfill(
        _receipt_from_proposal(proposal, channel_succeeded=channel_succeeded),
        now=now,
    )
    return planned


def _receipt_from_proposal(
    proposal: LedgerEntry,
    *,
    channel_succeeded: bool,
) -> ChannelReceipt:
    return ChannelReceipt(
        idempotency_key=proposal.idempotency_key,
        channel=proposal.channel,
        direction=proposal.direction,
        amount=proposal.amount,
        channel_succeeded=channel_succeeded,
        custody_account_id=proposal.custody_account_id,
        payment_task_id=proposal.payment_task_id,
        billing_transaction_id=proposal.billing_transaction_id,
        task_id=proposal.task_id,
        channel_target_ref=proposal.channel_target_ref,
        amount_unit=proposal.amount_unit,
        account_identifier=proposal.account_identifier,
        channel_event_id=proposal.channel_event_id,
    )


def _review_dispute(entry: LedgerEntry, *, now: datetime) -> dict[str, object]:
    from acn.services.wallet_dispute import (
        ChannelResultRecord,
        DisputeSource,
        WalletChannel,
        WalletDisputeRecord,
    )

    refund = entry.direction is LedgerDirection.CREDIT
    record = WalletDisputeRecord(
        dispute_id=f"order-cap:{entry.idempotency_key}",
        payment_task_id=entry.payment_task_id,
        status="open",
        source=DisputeSource.DISPUTED_SETTLEMENT,
        channel=WalletChannel.GOOGLE_PAY,
        reason=ORDER_CAP_REASON,
        suspended_entry_ids=[entry.idempotency_key],
        suspended_from={
            entry.idempotency_key: LedgerEntryStatus.RECEIPT_UNFILLED.value,
        },
        entry_suspension="suspended",
        ledger_suspension_applied=True,
        opened_at=now,
        channel_result=ChannelResultRecord(
            reported_outcome="channel_succeeded",
            funds_reversed=refund,
            disposition="channel_refund" if refund else "no_fund_movement",
            returned_to_escrow_account=False,
        ),
    )
    return record.model_dump(mode="json")
