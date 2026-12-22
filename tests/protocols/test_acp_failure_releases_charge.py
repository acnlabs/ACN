"""An explicit ACP failure must release occupancy for the next attempt."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.protocols.acp import AcpProtocol, AcpRejected
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_service import LedgerService
from acn.services.payment_charge_guard import occupy_payment_charge
from acn.services.stripe_receipt import FakeStripeAuthority
from tests.protocols.test_acp import _checkout
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_TOKEN = "spt_acp_test_token"


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed(manager: PaymentTaskManager) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="acp checkout",
        amount=_AMOUNT,
        currency=_CURRENCY,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


@pytest.mark.asyncio
async def test_explicit_acp_failure_does_not_block_next_attempt() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority(default_status="canceled")
    protocol = AcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    first = await protocol.settle(
        checkout_payload=_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-fail-1",
        human_confirmed=True,
        now=_NOW,
    )
    assert first.verdict == "failed"
    failed = await manager.get_task(task.task_id)
    assert failed is not None
    assert failed.status is PaymentTaskStatus.PAYMENT_FAILED
    occupied = await manager.redis.get(f"acn:payment:charge:{task.task_id}")
    assert occupied is None

    stripe.default_status = "succeeded"
    second = await protocol.settle(
        checkout_payload=_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-fail-2",
        human_confirmed=True,
        now=_NOW,
    )
    assert second.verdict == "accepted"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED

    with pytest.raises(AcpRejected, match="payment_already_succeeded"):
        await protocol.settle(
            checkout_payload=_checkout(),
            payment_task_id=task.task_id,
            idempotency_key="acp-fail-3",
            human_confirmed=True,
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_missing_stripe_receipt_releases_occupancy() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority()
    protocol = AcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    with pytest.raises(AcpRejected, match="missing_stripe_receipt"):
        await protocol.settle(
            checkout_payload=_checkout(),
            payment_task_id=task.task_id,
            idempotency_key="acp-missing-1",
            human_confirmed=True,
            payment_intent_id="pi_missing",
            now=_NOW,
        )
    occupied = await manager.redis.get(f"acn:payment:charge:{task.task_id}")
    assert occupied is None

    paid = await protocol.settle(
        checkout_payload=_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-missing-2",
        human_confirmed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"


@pytest.mark.asyncio
async def test_in_progress_occupancy_still_blocks_another_attempt() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority()
    protocol = AcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    await occupy_payment_charge(manager.redis, task.task_id, "acp-holder")
    with pytest.raises(AcpRejected, match="payment_charge_in_progress"):
        await protocol.settle(
            checkout_payload=_checkout(),
            payment_task_id=task.task_id,
            idempotency_key="acp-other",
            human_confirmed=True,
            now=_NOW,
        )
    occupied = await manager.redis.get(f"acn:payment:charge:{task.task_id}")
    assert occupied == "acp-holder"
