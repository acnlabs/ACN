"""Stripe receipt checks against the channel authority. No live Stripe."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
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
