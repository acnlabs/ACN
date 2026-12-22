"""Stripe receipt checks against the channel authority. No live Stripe."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntryStatus,
)
from acn.services.ledger_reconciliation import StripeAuthority
from acn.services.ledger_service import LedgerService
from acn.services.stripe_receipt import (
    ExpectedStripeCharge,
    FakeStripeAuthority,
    StripeReceipt,
    StripeReceiptRejected,
    StripeRequiresAction,
    validate_stripe_receipt,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _authority_receipt(**overrides: object) -> StripeReceipt:
    values: dict[str, object] = {
        "payment_intent_id": "pi_ok",
        "charge_id": "ch_ok",
        "amount": "25.00",
        "currency": "usd",
        "status": "succeeded",
    }
    values.update(overrides)
    return StripeReceipt(**values)  # type: ignore[arg-type]


def _ledger_receipt(**overrides: object) -> ChannelReceipt:
    values: dict[str, object] = {
        "idempotency_key": "outbox-stripe-1",
        "channel": LedgerChannel.STRIPE,
        "direction": LedgerDirection.DEBIT,
        "amount": "25.00",
        "channel_succeeded": True,
        "channel_target_ref": "pi_ok",
        "amount_unit": "usd",
        "payment_task_id": "pay-1",
        "task_id": "task-1",
    }
    values.update(overrides)
    return ChannelReceipt(**values)  # type: ignore[arg-type]


def test_matching_receipt_is_accepted_and_mismatch_is_not() -> None:
    expected = ExpectedStripeCharge(
        amount="25.00",
        currency="usd",
        payment_intent_id="pi_ok",
        charge_id="ch_ok",
    )
    assert validate_stripe_receipt(expected, _authority_receipt()).accepted is True
    assert (
        validate_stripe_receipt(expected, _authority_receipt(amount="9.00")).reason
        == "amount_mismatch"
    )
    pending = validate_stripe_receipt(
        expected, _authority_receipt(status="requires_action")
    )
    assert pending.pending is True
    assert pending.accepted is False
    assert pending.failed is False


@pytest.mark.asyncio
async def test_valid_saved_card_receipt_parks_then_backfill_succeeds() -> None:
    authority = StripeAuthority()
    charged = await authority.charge_off_session(
        amount="25.00",
        currency="usd",
        idempotency_key="outbox-stripe-1",
        payment_method_id="pm_saved_card",
    )
    replay = await authority.charge_off_session(
        amount="25.00",
        currency="usd",
        idempotency_key="outbox-stripe-1",
        payment_method_id="pm_saved_card",
    )
    assert charged.payment_intent_id == replay.payment_intent_id
    assert authority.charge_count == 1

    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    receipt = _ledger_receipt(channel_target_ref=charged.payment_intent_id)
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    assert parked.status is not LedgerEntryStatus.SUCCEEDED

    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_spt_receipt_can_backfill_success() -> None:
    authority = FakeStripeAuthority()
    charged = await authority.charge_off_session(
        amount="18.00",
        currency="usd",
        idempotency_key="outbox-spt",
        shared_payment_token="spt_agent_token",
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    receipt = _ledger_receipt(
        idempotency_key="outbox-spt",
        amount="18.00",
        channel_target_ref=charged.payment_intent_id,
    )
    await service.note_receipt_arrived(receipt, now=_NOW)
    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED
    assert authority.charge_count == 1


@pytest.mark.asyncio
async def test_mismatch_does_not_succeed_the_ledger() -> None:
    authority = FakeStripeAuthority()
    authority.seed(_authority_receipt(amount="9.00"))
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    receipt = _ledger_receipt()

    with pytest.raises(StripeReceiptRejected, match="amount_mismatch"):
        await service.note_receipt_arrived(receipt, now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-stripe-1") is None

    authority.seed(_authority_receipt())
    await service.note_receipt_arrived(receipt, now=_NOW)
    authority.seed(_authority_receipt(amount="9.00"))
    with pytest.raises(StripeReceiptRejected, match="amount_mismatch"):
        await service.backfill_from_receipt(receipt, now=_NOW)
    stored = await repo.get_by_idempotency_key("outbox-stripe-1")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.RECEIPT_UNFILLED
    assert stored.status is not LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_requires_action_stays_pending_and_is_not_failed() -> None:
    authority = FakeStripeAuthority(default_status="requires_action")
    charged = await authority.charge_off_session(
        amount="25.00",
        currency="usd",
        idempotency_key="outbox-3ds",
        payment_method_id="pm_saved_card",
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    receipt = _ledger_receipt(
        idempotency_key="outbox-3ds",
        channel_target_ref=charged.payment_intent_id,
    )

    with pytest.raises(StripeRequiresAction):
        await service.note_receipt_arrived(receipt, now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-3ds") is None

    authority.seed(
        StripeReceipt(
            payment_intent_id=charged.payment_intent_id,
            charge_id=charged.charge_id,
            amount="25.00",
            currency="usd",
            status="succeeded",
            payment_method_id="pm_saved_card",
        )
    )
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_payload_success_bit_cannot_override_authority() -> None:
    authority = FakeStripeAuthority()
    authority.seed(_authority_receipt(status="canceled"))
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    receipt = _ledger_receipt(channel_succeeded=True)

    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.FAILED
    assert filled.recovery_intent is None


@pytest.mark.asyncio
async def test_same_stripe_receipt_cannot_confirm_a_second_order() -> None:
    """A target reference alone is still one Stripe payment event.

    Event id and channel transaction id are both empty. The receipt
    must not confirm a second order, and a retry of the first order
    returns the row already booked.
    """
    authority = FakeStripeAuthority()
    authority.seed(
        _authority_receipt(payment_intent_id="pi_shared", charge_id="ch_shared")
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    first = _ledger_receipt(
        idempotency_key="order-a",
        channel_target_ref="pi_shared",
        payment_task_id="pay-a",
        task_id="task-a",
    )
    await service.note_receipt_arrived(first, now=_NOW)
    filled = await service.backfill_from_receipt(first, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED
    assert filled.channel_event_id == "stripe:pi_shared"

    second = _ledger_receipt(
        idempotency_key="order-b",
        channel_target_ref="pi_shared",
        payment_task_id="pay-b",
        task_id="task-b",
    )
    with pytest.raises(LedgerChannelEventConflict):
        await service.note_receipt_arrived(second, now=_NOW)
    assert await repo.get_by_idempotency_key("order-b") is None
    assert repo.stored_count() == 1

    retry = _ledger_receipt(
        idempotency_key="order-a-retry",
        channel_target_ref="pi_shared",
        payment_task_id="pay-a",
        task_id="task-a",
    )
    replayed = await service.backfill_from_receipt(retry, now=_NOW)
    assert replayed.status is LedgerEntryStatus.SUCCEEDED
    assert replayed.idempotency_key == "order-a"
    assert replayed.channel_event_id == "stripe:pi_shared"
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_stripe_refund_has_its_own_event_linked_to_the_payment() -> None:
    authority = FakeStripeAuthority()
    authority.seed(
        _authority_receipt(payment_intent_id="pi_shared", charge_id="ch_shared")
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    payment = _ledger_receipt(
        idempotency_key="pay-1",
        channel_target_ref="pi_shared",
        payment_task_id="pay-a",
    )
    await service.note_receipt_arrived(payment, now=_NOW)
    filled = await service.backfill_from_receipt(payment, now=_NOW)
    assert filled.channel_event_id == "stripe:pi_shared"

    refund = _ledger_receipt(
        idempotency_key="refund-1",
        direction=LedgerDirection.CREDIT,
        channel_target_ref="pi_shared",
        payment_task_id="pay-a",
    )
    await service.note_receipt_arrived(refund, now=_NOW)
    credited = await service.backfill_from_receipt(refund, now=_NOW)
    assert credited.status is LedgerEntryStatus.SUCCEEDED
    assert credited.channel_event_id == "stripe:pi_shared:refund"
    assert credited.channel_target_ref == "pi_shared"
    assert repo.stored_count() == 2


@pytest.mark.asyncio
async def test_stripe_event_id_is_scoped_to_the_account() -> None:
    authority = FakeStripeAuthority()
    authority.seed(
        _authority_receipt(payment_intent_id="pi_shared", charge_id="ch_shared")
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, stripe_authority=authority)
    first = _ledger_receipt(
        idempotency_key="acct-a",
        channel_target_ref="pi_shared",
        payment_task_id="pay-a",
        account_identifier="acct_a",
    )
    await service.note_receipt_arrived(first, now=_NOW)
    filled = await service.backfill_from_receipt(first, now=_NOW)
    assert filled.channel_event_id == "stripe:acct_a:pi_shared"

    other = _ledger_receipt(
        idempotency_key="acct-b",
        channel_target_ref="pi_shared",
        payment_task_id="pay-b",
        account_identifier="acct_b",
    )
    await service.note_receipt_arrived(other, now=_NOW)
    other_filled = await service.backfill_from_receipt(other, now=_NOW)
    assert other_filled.status is LedgerEntryStatus.SUCCEEDED
    assert other_filled.channel_event_id == "stripe:acct_b:pi_shared"

    clash = _ledger_receipt(
        idempotency_key="acct-a-again",
        channel_target_ref="pi_shared",
        payment_task_id="pay-c",
        account_identifier="acct_a",
    )
    with pytest.raises(LedgerChannelEventConflict):
        await service.note_receipt_arrived(clash, now=_NOW)
    assert repo.stored_count() == 2
