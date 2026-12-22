"""UCP refund replay must bind checkout before returning a historical result."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.ucp import UcpProtocol, UcpRejected
from acn.services.google_pay_receipt import (
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from acn.services.ledger_service import LedgerService
from tests.protocols.test_ucp import _checkout, _order
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_PAY_ID = "gpay_pay_ok"
_REFUND_ID = "gpay_refund_1"
_TOKEN = "gpay_tok_test"


@pytest.mark.asyncio
async def test_refund_replay_with_wrong_checkout_is_rejected() -> None:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="ucp checkout",
        amount=_AMOUNT,
        currency=_CURRENCY,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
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
            payment_id=_REFUND_ID,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol = UcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), google_pay_authority=google_pay),
        payment_tasks=manager,
        google_pay=google_pay,
    )
    paid = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-paid",
        payment_id=_PAY_ID,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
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
        idempotency_key="ucp-refund",
        refund_id=_REFUND_ID,
        now=_NOW,
    )
    assert refunded.verdict == "accepted"
    with pytest.raises(UcpRejected, match="checkout_mismatch"):
        await protocol.settle_after_sales(
            order_payload=_order(
                checkout_id="chk_other",
                adjustments=[
                    {
                        "id": "adj_refund_1",
                        "type": "refund",
                        "occurred_at": "2026-12-19T12:00:00Z",
                        "status": "completed",
                        "totals": [{"type": "total", "amount": -2500}],
                    }
                ],
            ),
            payment_task_id=task.task_id,
            idempotency_key="ucp-refund",
            refund_id=_REFUND_ID,
            now=_NOW,
        )
    replay_ok = await protocol.settle_after_sales(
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
        idempotency_key="ucp-refund",
        refund_id=_REFUND_ID,
        now=_NOW,
    )
    assert replay_ok.verdict == "accepted"
