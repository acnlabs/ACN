"""ACP checkout-token parse and wallet-layer acceptance.

No live OpenAI or Stripe calls. AP2 PaymentTask is the event source.
A parsed checkout token is not payment success. The human must click
Buy and confirm before Stripe acceptance. Stripe money stays on Stripe.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import LedgerChannel, LedgerEntryStatus
from acn.protocols.acp import (
    PROTOCOL_DISPLAY_NAME,
    AcpProtocol,
    AcpRejected,
    parse_checkout_token,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_service import LedgerService
from acn.services.stripe_receipt import FakeStripeAuthority, StripeReceipt
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_TOKEN = "spt_acp_test_token"
_PI = "pi_acp_ok"


def _checkout(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "cs_acp_1",
        "status": "ready_for_payment",
        "currency": "usd",
        "totals": [{"type": "total", "amount": 2500, "display_text": "Total"}],
        "fulfillment_address": {
            "name": "Ada Lovelace",
            "line_one": "123 Market St",
            "city": "San Francisco",
            "state": "CA",
            "country": "US",
            "postal_code": "94103",
        },
        "payment_data": {
            "token": _TOKEN,
            "provider": "stripe",
        },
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
        task_description="acp checkout",
        amount=_AMOUNT,
        currency=_CURRENCY,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _protocol(
    *,
    stripe: FakeStripeAuthority | None,
    manager: PaymentTaskManager,
) -> tuple[AcpProtocol, LedgerService, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, stripe_authority=stripe)
    protocol = AcpProtocol(
        ledger=ledger,
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    return protocol, ledger, repo


def _seed_stripe(stripe: FakeStripeAuthority, *, status: str = "succeeded") -> None:
    stripe.seed(
        StripeReceipt(
            payment_intent_id=_PI,
            charge_id="ch_acp_ok",
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=status,
            shared_payment_token=_TOKEN,
        )
    )


def test_checkout_token_parse_succeeds_and_missing_token_is_rejected() -> None:
    parsed = parse_checkout_token(_checkout())
    assert parsed.checkout_session_id == "cs_acp_1"
    assert parsed.payment_token == _TOKEN
    assert parsed.amount == _AMOUNT
    assert parsed.currency == "usd"
    assert parsed.fulfillment_confirmed is True

    missing = _checkout()
    missing["payment_data"] = {"provider": "stripe"}
    with pytest.raises(AcpRejected, match="missing_token"):
        parse_checkout_token(missing)
    with pytest.raises(AcpRejected, match="missing_checkout"):
        parse_checkout_token(None)
    with pytest.raises(AcpRejected, match="raw_card_material"):
        parse_checkout_token(_checkout(card_number="4111111111111111"))
    with pytest.raises(AcpRejected, match="unknown_status"):
        parse_checkout_token(_checkout(status="paid_unattended"))
    with pytest.raises(AcpRejected, match="unsupported_provider"):
        parse_checkout_token(
            _checkout(payment_data={"token": _TOKEN, "provider": "paypal"})
        )


@pytest.mark.asyncio
async def test_before_buy_confirm_stays_pending_and_does_not_charge() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)

    parsed_only = protocol.parse(_checkout())
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED
    assert parsed_only.payment_token == _TOKEN

    result = await protocol.settle(
        checkout_payload=_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-pending-1",
        human_confirmed=False,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.verdict != "accepted"
    assert result.reason == "human_confirmation_required"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert stripe.charge_count == 0
    assert repo.stored_count() == 0


@pytest.mark.asyncio
async def test_after_confirm_matching_stripe_receipt_accepted() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    _seed_stripe(stripe)
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="acp-ok-1",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.settlement_destination == "merchant_stripe_balance"
    assert result.channel is LedgerChannel.STRIPE
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert result.payment_task is not None
    assert result.payment_task.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert result.payment_task.task_metadata["protocol"] == PROTOCOL_DISPLAY_NAME
    replay = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="acp-ok-1",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert stripe.charge_count == 0
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_3ds_requires_action_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    _seed_stripe(stripe, status="requires_action")
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="authentication_required"),
        payment_task_id=task.task_id,
        idempotency_key="acp-3ds-1",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.reason == "requires_action"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert stripe.charge_count == 0
    assert await repo.get_by_idempotency_key("acp-3ds-1") is None

    stripe_after = FakeStripeAuthority()
    _seed_stripe(stripe_after, status="requires_action")
    protocol_after, _ledger_after, repo_after = _protocol(
        stripe=stripe_after,
        manager=manager,
    )
    pending_charge = await protocol_after.settle(
        checkout_payload=_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-3ds-2",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert pending_charge.verdict == "pending"
    assert pending_charge.reason == "requires_action"
    assert await repo_after.get_by_idempotency_key("acp-3ds-2") is None


@pytest.mark.asyncio
async def test_payload_success_flag_cannot_override_stripe_authority() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    _seed_stripe(stripe, status="canceled")
    protocol, _ledger, _repo = _protocol(stripe=stripe, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="completed", success=True),
        payment_task_id=task.task_id,
        idempotency_key="acp-claim-1",
        human_confirmed=True,
        payment_intent_id=_PI,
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
async def test_euro_receipt_cannot_confirm_a_dollar_order() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    stripe.seed(
        StripeReceipt(
            payment_intent_id=_PI,
            charge_id="ch_acp_eur",
            amount="1.00",
            currency="eur",
            status="succeeded",
            shared_payment_token=_TOKEN,
        )
    )
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    checkout_mismatch = await protocol.settle(
        checkout_payload=_checkout(
            currency="eur",
            totals=[{"type": "total", "amount": 100, "display_text": "Total"}],
        ),
        payment_task_id=task.task_id,
        idempotency_key="acp-eur-checkout",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert checkout_mismatch.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert await repo.get_by_idempotency_key("acp-eur-checkout") is None

    receipt_mismatch = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="acp-eur-receipt",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert receipt_mismatch.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    parked = await repo.get_by_idempotency_key("acp-eur-receipt")
    assert parked is None or parked.status is not LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_same_stripe_receipt_cannot_confirm_two_orders() -> None:
    manager = await _manager()
    first = await _seed_task(manager)
    second = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    _seed_stripe(stripe)
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    accepted = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=first.task_id,
        idempotency_key="acp-shared-a",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert accepted.verdict == "accepted"
    with pytest.raises(AcpRejected):
        await protocol.settle(
            checkout_payload=_checkout(status="completed", id="cs_acp_2"),
            payment_task_id=second.task_id,
            idempotency_key="acp-shared-b",
            human_confirmed=True,
            payment_intent_id=_PI,
            now=_NOW,
        )
    stored_second = await repo.get_by_idempotency_key("acp-shared-b")
    assert stored_second is None or stored_second.status is not LedgerEntryStatus.SUCCEEDED
    first_row = await repo.get_by_idempotency_key("acp-shared-a")
    assert first_row is not None
    assert first_row.status is LedgerEntryStatus.SUCCEEDED
    assert first_row.channel_event_id == f"stripe:{_PI}"
    second_task = await manager.get_task(second.task_id)
    assert second_task is not None
    assert second_task.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    replay = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=first.task_id,
        idempotency_key="acp-shared-a",
        human_confirmed=True,
        payment_intent_id=_PI,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert replay.ledger_entry is not None
    assert replay.ledger_entry.idempotency_key == "acp-shared-a"
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_completed_checkout_cannot_charge_again() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, _repo = _protocol(stripe=stripe, manager=manager)
    result = await protocol.settle(
        checkout_payload=_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="acp-completed-recharge",
        human_confirmed=True,
        now=_NOW,
    )
    assert result.verdict != "accepted"
    assert stripe.charge_count == 0
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
