"""UCP discovery, Google Pay checkout, and after-sales.

No live Google or Shopify calls. AP2 PaymentTask is the event source.
Discovery is not payment. The human stays in Google Pay until the
wallet completes. After-sales does not mark the original payment
succeeded. No prior Google Pay client existed in this repository.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import LedgerChannel, LedgerDirection, LedgerEntryStatus
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.ucp import (
    PROTOCOL_DISPLAY_NAME,
    UcpProtocol,
    UcpRejected,
    parse_after_sales,
    parse_checkout,
    parse_discovery,
)
from acn.services.google_pay_receipt import (
    STATUS_PENDING,
    STATUS_REFUND_PENDING,
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from acn.services.ledger_service import LedgerService
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_PAY_ID = "gpay_pay_ok"
_REFUND_ID = "gpay_refund_1"
_TOKEN = "gpay_tok_test"


def _discovery() -> dict[str, object]:
    return {
        "query": "fasteners",
        "products": [
            {
                "id": "prod_fasteners",
                "variants": [{"id": "var_fasteners"}],
            }
        ],
    }


def _checkout(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "chk_ucp_1",
        "status": "complete_in_progress",
        "currency": "USD",
        "totals": [{"type": "total", "amount": 2500}],
        "continue_url": "https://merchant.test/checkout/chk_ucp_1",
        "payment": {
            "instruments": [
                {
                    "id": "pi_gpay_1",
                    "handler_id": "gpay_handler",
                    "type": "card",
                    "credential": {"type": "token", "token": _TOKEN},
                }
            ]
        },
    }
    payload.update(overrides)
    return payload


def _order(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "ord_ucp_1",
        "checkout_id": "chk_ucp_1",
        "currency": "USD",
        "adjustments": [
            {
                "id": "adj_refund_1",
                "type": "refund",
                "occurred_at": "2026-12-19T12:00:00Z",
                "status": "pending",
                "totals": [{"type": "total", "amount": -2500}],
            }
        ],
    }
    payload.update(overrides)
    return payload


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed_task(manager: PaymentTaskManager) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="ucp checkout",
        amount=_AMOUNT,
        currency=_CURRENCY,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _protocol(
    *,
    google_pay: FakeGooglePayChannel | None,
    manager: PaymentTaskManager,
) -> tuple[UcpProtocol, LedgerService, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, google_pay_authority=google_pay)
    protocol = UcpProtocol(
        ledger=ledger,
        payment_tasks=manager,
        google_pay=google_pay,
    )
    return protocol, ledger, repo


def test_discovery_and_after_sales_parse_published_fields() -> None:
    offer = parse_discovery(_discovery())
    assert offer.product_ids == ("prod_fasteners",)
    assert offer.variant_ids == ("var_fasteners",)
    checkout = parse_checkout(_checkout())
    assert checkout.checkout_id == "chk_ucp_1"
    assert checkout.amount == _AMOUNT
    assert checkout.payment_token == _TOKEN
    after_sales = parse_after_sales(_order())
    assert after_sales.adjustment_type == "refund"
    assert after_sales.status == "pending"
    with pytest.raises(UcpRejected, match="unknown_status"):
        parse_checkout(_checkout(status="paid_unattended"))
    with pytest.raises(UcpRejected, match="unknown_adjustment_status"):
        parse_after_sales(
            _order(
                adjustments=[
                    {
                        "id": "adj_bad",
                        "type": "refund",
                        "occurred_at": "2026-12-19T12:00:00Z",
                        "status": "settled_silently",
                    }
                ]
            )
        )


@pytest.mark.asyncio
async def test_discovery_alone_is_not_payment_success() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    result = await protocol.settle_discovery(
        discovery_payload=_discovery(),
        payment_task_id=task.task_id,
        claimed_success=True,
    )
    assert result.verdict == "pending"
    assert result.verdict != "accepted"
    assert result.reason == "discovery_is_not_payment"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert google_pay.retrieve_count == 0
    assert repo.stored_count() == 0


@pytest.mark.asyncio
async def test_human_in_google_pay_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_PENDING,
            token=_TOKEN,
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="requires_escalation"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-gpay-pending",
        payment_id=_PAY_ID,
        human_completed=False,
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.reason == "human_in_google_pay"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert google_pay.retrieve_count == 0
    assert repo.stored_count() == 0

    started = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-gpay-started",
        payment_id=_PAY_ID,
        human_completed=True,
        claimed_success=True,
        now=_NOW,
    )
    assert started.verdict == "pending"
    assert started.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING


@pytest.mark.asyncio
async def test_after_google_pay_matching_receipt_accepted() -> None:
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
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-ok-1",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.settlement_destination == "google_pay"
    assert result.channel is LedgerChannel.GOOGLE_PAY
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert result.payment_task is not None
    assert result.payment_task.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert result.payment_task.task_metadata["protocol"] == PROTOCOL_DISPLAY_NAME
    replay = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-ok-1",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_settle_does_not_downgrade_a_confirmed_payment() -> None:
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
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-keep-paid",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    replay = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-keep-paid",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED

    with pytest.raises(UcpRejected, match="payment_already_succeeded"):
        await protocol.settle(
            checkout_payload=_checkout(status="requires_escalation"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-keep-pending",
            payment_id=_PAY_ID,
            human_completed=False,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_PENDING
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_second_key_and_payment_id_cannot_debit_an_already_paid_task() -> None:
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
    second_pay_id = "gpay_pay_second"
    google_pay.seed(
        GooglePayReceipt(
            payment_id=second_pay_id,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-paid-first",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    retrieves_after_first = google_pay.retrieve_count
    assert retrieves_after_first > 0
    with pytest.raises(UcpRejected, match="payment_already_succeeded"):
        await protocol.settle(
            checkout_payload=_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-paid-second",
            payment_id=second_pay_id,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id == _PAY_ID
    assert google_pay.retrieve_count == retrieves_after_first
    assert repo.stored_count() == 1
    assert await repo.get_by_idempotency_key("ucp-paid-second") is None
    rows = await ledger.list_by_payment_task_id(task.task_id)
    succeeded_debits = [
        row
        for row in rows
        if row.direction is LedgerDirection.DEBIT
        and row.status is LedgerEntryStatus.SUCCEEDED
    ]
    assert len(succeeded_debits) == 1
    assert succeeded_debits[0].idempotency_key == "ucp-paid-first"


@pytest.mark.asyncio
async def test_same_payment_id_replay_is_not_a_new_payment() -> None:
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
    protocol, ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-same-pay-a",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    same_key = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-same-pay-a",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert same_key.verdict == "accepted"
    with pytest.raises(UcpRejected, match="payment_already_succeeded"):
        await protocol.settle(
            checkout_payload=_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-same-pay-b",
            payment_id=_PAY_ID,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id == _PAY_ID
    assert repo.stored_count() == 1
    assert await repo.get_by_idempotency_key("ucp-same-pay-b") is None
    rows = await ledger.list_by_payment_task_id(task.task_id)
    succeeded_debits = [
        row
        for row in rows
        if row.direction is LedgerDirection.DEBIT
        and row.status is LedgerEntryStatus.SUCCEEDED
    ]
    assert len(succeeded_debits) == 1
    assert succeeded_debits[0].idempotency_key == "ucp-same-pay-a"


@pytest.mark.asyncio
async def test_after_sales_refund_stays_pending_until_authority_confirms() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-paid-1",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"

    pending = await protocol.settle_after_sales(
        order_payload=_order(),
        payment_task_id=task.task_id,
        idempotency_key="ucp-refund-1",
        refund_id=_REFUND_ID,
        claimed_success=True,
        now=_NOW,
    )
    assert pending.verdict == "pending"
    assert pending.reason == "after_sales_pending"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert await repo.get_by_idempotency_key("ucp-refund-1") is None

    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id=_REFUND_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_REFUND_PENDING,
        )
    )
    still_pending = await protocol.settle_after_sales(
        order_payload=_order(
            adjustments=[
                {
                    "id": "adj_refund_1",
                    "type": "refund",
                    "occurred_at": "2026-12-19T12:00:00Z",
                    "status": "completed",
                    "totals": [{"type": "total", "amount": -2500}],
                }
            ]
        ),
        payment_task_id=task.task_id,
        idempotency_key="ucp-refund-1",
        refund_id=_REFUND_ID,
        claimed_success=True,
        now=_NOW,
    )
    assert still_pending.verdict == "pending"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    original = await repo.get_by_idempotency_key("ucp-paid-1")
    assert original is not None
    assert original.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_payload_success_flag_cannot_override_google_pay_authority() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="failed",
        )
    )
    protocol, _ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="completed", success=True),
        payment_task_id=task.task_id,
        idempotency_key="ucp-claim-1",
        payment_id=_PAY_ID,
        human_completed=True,
        claimed_success=True,
        now=_NOW,
    )
    assert result.verdict == "failed"
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.FAILED
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_FAILED
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED


@pytest.mark.asyncio
async def test_checkout_currency_must_match_the_payment_task() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount="1.00",
            currency="eur",
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(
            status="completed",
            currency="EUR",
            totals=[{"type": "total", "amount": 100}],
        ),
        payment_task_id=task.task_id,
        idempotency_key="ucp-eur-1",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert result.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert await repo.get_by_idempotency_key("ucp-eur-1") is None


@pytest.mark.asyncio
async def test_after_sales_keeps_original_payment_id_and_confirmation_time() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
        )
    )
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id=_REFUND_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, _ledger, _repo = _protocol(google_pay=google_pay, manager=manager)
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-keep-pay",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    confirmed = await manager.get_task(task.task_id)
    assert confirmed is not None
    original_payment_id = confirmed.payment_id
    original_confirmed_at = confirmed.payment_confirmed_at
    refunded = await protocol.settle_after_sales(
        order_payload=_order(
            adjustments=[
                {
                    "id": "adj_refund_1",
                    "type": "refund",
                    "occurred_at": "2026-12-19T12:00:00Z",
                    "status": "completed",
                    "totals": [{"type": "total", "amount": -2500}],
                }
            ]
        ),
        payment_task_id=task.task_id,
        idempotency_key="ucp-keep-refund",
        refund_id=_REFUND_ID,
        now=_NOW,
    )
    assert refunded.payment_task is not None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.payment_id == original_payment_id
    assert stored.payment_confirmed_at == original_confirmed_at
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("after_sales_reference") == _REFUND_ID
    assert stored.task_metadata.get("original_payment_idempotency_key") == "ucp-keep-pay"
    assert stored.task_metadata.get("original_payment_id") == _PAY_ID
    refund_row = await _repo.get_by_idempotency_key("ucp-keep-refund")
    assert refund_row is not None
    assert refund_row.direction is LedgerDirection.CREDIT
    assert refund_row.payment_task_id == task.task_id


def _completed_refund_order(**overrides: object) -> dict[str, object]:
    payload = _order(
        adjustments=[
            {
                "id": "adj_refund_1",
                "type": "refund",
                "occurred_at": "2026-12-19T12:00:00Z",
                "status": "completed",
                "totals": [{"type": "total", "amount": -2500}],
            }
        ]
    )
    payload.update(overrides)
    return payload


async def _pay_task(
    protocol: UcpProtocol,
    task: PaymentTask,
    *,
    idempotency_key: str,
) -> None:
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key=idempotency_key,
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"


@pytest.mark.asyncio
async def test_refund_against_unpaid_task_is_rejected() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id=_REFUND_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    with pytest.raises(UcpRejected, match="refund_requires_paid_task"):
        await protocol.settle_after_sales(
            order_payload=_completed_refund_order(),
            payment_task_id=task.task_id,
            idempotency_key="ucp-unpaid-refund",
            refund_id=_REFUND_ID,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id is None
    assert await repo.get_by_idempotency_key("ucp-unpaid-refund") is None
    assert repo.stored_count() == 0


@pytest.mark.asyncio
async def test_refund_exceeding_remaining_amount_is_rejected() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
        )
    )
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_over",
            amount="30.00",
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-paid-over")
    with pytest.raises(UcpRejected, match="refund_exceeds_remaining"):
        await protocol.settle_after_sales(
            order_payload=_order(
                adjustments=[
                    {
                        "id": "adj_refund_over",
                        "type": "refund",
                        "occurred_at": "2026-12-19T12:00:00Z",
                        "status": "completed",
                        "totals": [{"type": "total", "amount": -3000}],
                    }
                ]
            ),
            payment_task_id=task.task_id,
            idempotency_key="ucp-refund-over",
            refund_id="gpay_refund_over",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id == _PAY_ID
    assert await repo.get_by_idempotency_key("ucp-refund-over") is None
    original = await repo.get_by_idempotency_key("ucp-paid-over")
    assert original is not None
    assert original.status is LedgerEntryStatus.SUCCEEDED
    assert original.direction is LedgerDirection.DEBIT


@pytest.mark.asyncio
async def test_refund_replay_is_not_treated_as_payment() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
        )
    )
    google_pay.seed_refund(
        GooglePayReceipt(
            payment_id=_REFUND_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, _ledger, repo = _protocol(google_pay=google_pay, manager=manager)
    await _pay_task(protocol, task, idempotency_key="ucp-paid-replay")
    confirmed = await manager.get_task(task.task_id)
    assert confirmed is not None
    original_payment_id = confirmed.payment_id
    original_confirmed_at = confirmed.payment_confirmed_at
    refunded = await protocol.settle_after_sales(
        order_payload=_completed_refund_order(),
        payment_task_id=task.task_id,
        idempotency_key="ucp-refund-replay",
        refund_id=_REFUND_ID,
        now=_NOW,
    )
    assert refunded.verdict == "accepted"
    refund_row = await repo.get_by_idempotency_key("ucp-refund-replay")
    assert refund_row is not None
    assert refund_row.direction is LedgerDirection.CREDIT
    assert refund_row.status is LedgerEntryStatus.SUCCEEDED

    with pytest.raises(UcpRejected, match="refund_entry_is_not_payment"):
        await protocol.settle(
            checkout_payload=_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-refund-replay",
            payment_id=_PAY_ID,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.payment_id == original_payment_id
    assert stored.payment_confirmed_at == original_confirmed_at
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    replayed = await repo.get_by_idempotency_key("ucp-refund-replay")
    assert replayed is not None
    assert replayed.direction is LedgerDirection.CREDIT
    payment_row = await repo.get_by_idempotency_key("ucp-paid-replay")
    assert payment_row is not None
    assert payment_row.direction is LedgerDirection.DEBIT
    assert repo.stored_count() == 2
