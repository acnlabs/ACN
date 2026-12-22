"""Concurrent UCP pay and refund cannot exceed one order.

Both requests finish the pre-check and receive their own channel
receipt. Only one full payment may succeed. Refund credits that
succeed must stay within the paid amount. A channel result that does
not fit is kept for manual review.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntryStatus,
)
from acn.protocols.ap2.core import PaymentTaskStatus
from acn.protocols.ucp.protocol import UcpRejected, UcpSettlement
from acn.services.google_pay_receipt import (
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from tests.protocols.test_ucp import (
    _AMOUNT,
    _CURRENCY,
    _NOW,
    _PAY_ID,
    _TOKEN,
    _checkout,
    _manager,
    _order,
    _pay_task,
    _protocol,
    _seed_task,
)


class _GateChannel(FakeGooglePayChannel):
    """Hold the first retrieve of each id until every peer has entered."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = True
        self.seen: set[str] = set()
        self.release = asyncio.Event()
        self._needed = 2

    async def _wait(self, payment_id: str) -> None:
        if not self.gate:
            return
        key = payment_id.strip()
        if key in self.seen:
            return
        self.seen.add(key)
        if len(self.seen) >= self._needed:
            self.release.set()
        await self.release.wait()

    async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
        await self._wait(payment_id)
        return await super().retrieve_receipt(payment_id)

    async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
        await self._wait(refund_id)
        return await super().retrieve_refund(refund_id)


def _refund_order(*, cents: int, adjustment_id: str) -> dict[str, object]:
    return _order(
        adjustments=[
            {
                "id": adjustment_id,
                "type": "refund",
                "occurred_at": "2026-12-19T12:00:00Z",
                "status": "completed",
                "totals": [{"type": "total", "amount": -cents}],
            }
        ]
    )


def _succeeded_sum(rows: list, direction: LedgerDirection) -> Decimal:
    total = Decimal("0")
    for row in rows:
        if row.direction is direction and row.status is LedgerEntryStatus.SUCCEEDED:
            total += Decimal(row.amount)
    return total


def _accepted(results: list[object]) -> list[UcpSettlement]:
    return [
        item
        for item in results
        if isinstance(item, UcpSettlement) and item.verdict == "accepted"
    ]


@pytest.mark.asyncio
async def test_concurrent_full_payments_cannot_exceed_the_order() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    second_pay_id = "gpay_pay_parallel"
    for pay_id in (_PAY_ID, second_pay_id):
        google_pay.seed(
            GooglePayReceipt(
                payment_id=pay_id,
                amount=_AMOUNT,
                currency=_CURRENCY,
                status=STATUS_SUCCEEDED,
                token=_TOKEN,
            )
        )
    protocol, ledger, _repo = _protocol(google_pay=google_pay, manager=manager)

    async def settle(key: str, pay_id: str) -> UcpSettlement:
        return await protocol.settle(
            checkout_payload=_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key=key,
            payment_id=pay_id,
            human_completed=True,
            now=_NOW,
        )

    results = await asyncio.wait_for(
        asyncio.gather(
            settle("ucp-cap-pay-a", _PAY_ID),
            settle("ucp-cap-pay-b", second_pay_id),
            return_exceptions=True,
        ),
        timeout=5,
    )
    rows = await ledger.list_by_payment_task_id(task.task_id)
    debits = [row for row in rows if row.direction is LedgerDirection.DEBIT]
    succeeded = [row for row in debits if row.status is LedgerEntryStatus.SUCCEEDED]
    assert len(succeeded) == 1
    assert _succeeded_sum(rows, LedgerDirection.DEBIT) == Decimal(_AMOUNT)
    assert len(_accepted(results)) == 1
    refused = [
        item
        for item in results
        if isinstance(item, UcpRejected)
        or (isinstance(item, UcpSettlement) and item.verdict != "accepted")
    ]
    held = [row for row in debits if row.status is not LedgerEntryStatus.SUCCEEDED]
    if held:
        assert len(held) == 1
        assert held[0].status is LedgerEntryStatus.SUSPENDED
        assert held[0].receipt_payload
        dispute = held[0].wallet_dispute
        assert isinstance(dispute, dict)
        assert dispute.get("status") == "open"
    else:
        assert refused
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED


@pytest.mark.asyncio
async def test_concurrent_refunds_cannot_exceed_the_paid_amount() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    for refund_id in ("gpay_refund_a", "gpay_refund_b"):
        google_pay.seed_refund(
            GooglePayReceipt(
                payment_id=refund_id,
                amount="20.00",
                currency=_CURRENCY,
                status="refund_completed",
            )
        )
    protocol, ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-cap-paid")

    async def refund(key: str, refund_id: str, adjustment_id: str) -> UcpSettlement:
        return await protocol.settle_after_sales(
            order_payload=_refund_order(cents=2000, adjustment_id=adjustment_id),
            payment_task_id=task.task_id,
            idempotency_key=key,
            refund_id=refund_id,
            now=_NOW,
        )

    results = await asyncio.wait_for(
        asyncio.gather(
            refund("ucp-cap-refund-a", "gpay_refund_a", "adj_refund_a"),
            refund("ucp-cap-refund-b", "gpay_refund_b", "adj_refund_b"),
            return_exceptions=True,
        ),
        timeout=5,
    )
    rows = await ledger.list_by_payment_task_id(task.task_id)
    assert _succeeded_sum(rows, LedgerDirection.DEBIT) == Decimal(_AMOUNT)
    assert _succeeded_sum(rows, LedgerDirection.CREDIT) == Decimal("20.00")
    assert len(_accepted(results)) == 1
    credits = [row for row in rows if row.direction is LedgerDirection.CREDIT]
    held = [row for row in credits if row.status is not LedgerEntryStatus.SUCCEEDED]
    refused = [
        item
        for item in results
        if isinstance(item, UcpRejected)
        or (isinstance(item, UcpSettlement) and item.verdict != "accepted")
    ]
    if held:
        assert len(held) == 1
        assert held[0].status is LedgerEntryStatus.SUSPENDED
        assert held[0].receipt_payload
        dispute = held[0].wallet_dispute
        assert isinstance(dispute, dict)
        assert dispute.get("status") == "open"
    else:
        assert refused
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id == _PAY_ID


@pytest.mark.asyncio
async def test_concurrent_partial_refunds_within_the_order_both_succeed() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = _GateChannel()
    google_pay.gate = False
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    for refund_id in ("gpay_refund_c", "gpay_refund_d"):
        google_pay.seed_refund(
            GooglePayReceipt(
                payment_id=refund_id,
                amount="10.00",
                currency=_CURRENCY,
                status="refund_completed",
            )
        )
    protocol, ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-cap-paid-partial")
    google_pay.gate = True
    google_pay.seen.clear()
    google_pay.release = asyncio.Event()

    async def refund(key: str, refund_id: str, adjustment_id: str) -> UcpSettlement:
        return await protocol.settle_after_sales(
            order_payload=_refund_order(cents=1000, adjustment_id=adjustment_id),
            payment_task_id=task.task_id,
            idempotency_key=key,
            refund_id=refund_id,
            now=_NOW,
        )

    results = await asyncio.wait_for(
        asyncio.gather(
            refund("ucp-cap-refund-c", "gpay_refund_c", "adj_refund_c"),
            refund("ucp-cap-refund-d", "gpay_refund_d", "adj_refund_d"),
            return_exceptions=True,
        ),
        timeout=5,
    )
    rows = await ledger.list_by_payment_task_id(task.task_id)
    assert _succeeded_sum(rows, LedgerDirection.CREDIT) == Decimal("20.00")
    assert len(_accepted(results)) == 2
    assert all(item.verdict == "accepted" for item in results if isinstance(item, UcpSettlement))
    credits = [row for row in rows if row.direction is LedgerDirection.CREDIT]
    assert len(credits) == 2
    assert all(row.status is LedgerEntryStatus.SUCCEEDED for row in credits)


@pytest.mark.asyncio
async def test_excess_payment_receipt_is_suspended() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    second_pay_id = "gpay_pay_excess"
    for pay_id in (_PAY_ID, second_pay_id):
        google_pay.seed(
            GooglePayReceipt(
                payment_id=pay_id,
                amount=_AMOUNT,
                currency=_CURRENCY,
                status=STATUS_SUCCEEDED,
                token=_TOKEN,
            )
        )
    protocol, ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-cap-paid-excess")
    held = await ledger.book_within_order_cap(
        ChannelReceipt(
            idempotency_key="ucp-cap-pay-excess",
            channel=LedgerChannel.GOOGLE_PAY,
            direction=LedgerDirection.DEBIT,
            amount=_AMOUNT,
            channel_succeeded=True,
            payment_task_id=task.task_id,
            billing_transaction_id=second_pay_id,
            channel_target_ref=second_pay_id,
            amount_unit=_CURRENCY,
            channel_event_id=f"google_pay:{second_pay_id}",
        ),
        order_amount=_AMOUNT,
        now=_NOW,
    )
    assert held.status is LedgerEntryStatus.SUSPENDED
    assert held.receipt_payload
    dispute = held.wallet_dispute
    assert isinstance(dispute, dict)
    assert dispute.get("status") == "open"
    rows = await ledger.list_by_payment_task_id(task.task_id)
    assert _succeeded_sum(rows, LedgerDirection.DEBIT) == Decimal(_AMOUNT)


@pytest.mark.asyncio
async def test_excess_refund_receipt_is_suspended() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_first",
            amount="20.00",
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_excess",
            amount="20.00",
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-cap-paid-refund-excess")
    first = await protocol.settle_after_sales(
        order_payload=_refund_order(cents=2000, adjustment_id="adj_refund_first"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-cap-refund-first",
        refund_id="gpay_refund_first",
        now=_NOW,
    )
    assert first.verdict == "accepted"
    held = await ledger.book_within_order_cap(
        ChannelReceipt(
            idempotency_key="ucp-cap-refund-excess",
            channel=LedgerChannel.GOOGLE_PAY,
            direction=LedgerDirection.CREDIT,
            amount="20.00",
            channel_succeeded=True,
            payment_task_id=task.task_id,
            billing_transaction_id="gpay_refund_excess",
            channel_target_ref="gpay_refund_excess",
            amount_unit=_CURRENCY,
            channel_event_id="google_pay:gpay_refund_excess",
        ),
        order_amount=_AMOUNT,
        now=_NOW,
    )
    assert held.status is LedgerEntryStatus.SUSPENDED
    assert held.receipt_payload
    dispute = held.wallet_dispute
    assert isinstance(dispute, dict)
    assert dispute.get("status") == "open"
    rows = await ledger.list_by_payment_task_id(task.task_id)
    assert _succeeded_sum(rows, LedgerDirection.CREDIT) == Decimal("20.00")
