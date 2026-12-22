"""Stripe receipt checks for the ACN ledger.

A payload arriving is not success. The Stripe authority is asked for
its own record, and that record is accepted only when amount, currency,
payment intent or charge id, and status ``succeeded`` match the expected
charge. ``requires_action`` stays pending.

This module does not call Stripe and does not write a second ledger.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Protocol
from uuid import uuid4

import structlog

from ..core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    channel_event_id_for,
    normalize_amount,
)

logger = structlog.get_logger(__name__)

STATUS_SUCCEEDED = "succeeded"
STATUS_REQUIRES_ACTION = "requires_action"
STATUS_REQUIRES_CONFIRMATION = "requires_confirmation"
STATUS_PROCESSING = "processing"
STATUS_CANCELED = "canceled"
STATUS_REQUIRES_PAYMENT_METHOD = "requires_payment_method"

_PENDING_STATUSES = frozenset(
    {
        STATUS_REQUIRES_ACTION,
        STATUS_REQUIRES_CONFIRMATION,
        STATUS_PROCESSING,
    }
)
_FAILED_STATUSES = frozenset({STATUS_CANCELED, STATUS_REQUIRES_PAYMENT_METHOD})


class StripeReceiptRejected(ValueError):
    """The Stripe receipt does not match the expected charge."""


class StripeReceiptUnchecked(RuntimeError):
    """A Stripe receipt was offered without an authority to check it."""


class StripeRequiresAction(RuntimeError):
    """3DS or another action is still required. Not success and not failure."""

    def __init__(self, receipt: StripeReceipt) -> None:
        self.receipt = receipt
        super().__init__("Stripe charge requires action before it can succeed")


@dataclass(frozen=True, slots=True)
class StripeReceipt:
    """One PaymentIntent or charge snapshot from the Stripe authority."""

    payment_intent_id: str | None
    charge_id: str | None
    amount: str
    currency: str
    status: str
    payment_method_id: str | None = None
    shared_payment_token: str | None = None


@dataclass(frozen=True, slots=True)
class ExpectedStripeCharge:
    """The charge a receipt must match before it can be accepted."""

    amount: str
    currency: str
    payment_intent_id: str | None = None
    charge_id: str | None = None


@dataclass(frozen=True, slots=True)
class StripeReceiptVerdict:
    """Outcome of one receipt check. Pending is neither accepted nor failed."""

    accepted: bool
    pending: bool
    failed: bool
    reason: str
    receipt: StripeReceipt | None = None


class StripeReceiptAuthority(Protocol):
    """Stripe as the amount authority. Tests inject a fake. No live I/O."""

    async def retrieve_receipt(self, payment_ref: str) -> StripeReceipt | None:
        """Return the authority's own record for a payment intent or charge id."""
        ...

    async def charge_off_session(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        payment_method_id: str | None = None,
        shared_payment_token: str | None = None,
    ) -> StripeReceipt:
        """Charge a saved card or Shared Payment Token without a checkout UI."""
        ...


def validate_stripe_receipt(
    expected: ExpectedStripeCharge,
    receipt: StripeReceipt | None,
) -> StripeReceiptVerdict:
    """Accept a receipt only when amount, currency, id, and status all match."""
    if receipt is None:
        return StripeReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason="missing_receipt",
            receipt=None,
        )

    status = receipt.status.strip().lower()
    if status in _PENDING_STATUSES:
        return StripeReceiptVerdict(
            accepted=False,
            pending=True,
            failed=False,
            reason=status,
            receipt=receipt,
        )

    mismatch = _mismatch_reason(expected, receipt)
    if mismatch is not None:
        return StripeReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason=mismatch,
            receipt=receipt,
        )

    if status == STATUS_SUCCEEDED:
        return StripeReceiptVerdict(
            accepted=True,
            pending=False,
            failed=False,
            reason="matched",
            receipt=receipt,
        )

    failed = status in _FAILED_STATUSES or status != STATUS_SUCCEEDED
    return StripeReceiptVerdict(
        accepted=False,
        pending=False,
        failed=failed,
        reason="status_not_succeeded",
        receipt=receipt,
    )


def expected_charge_from_receipt(receipt: ChannelReceipt) -> ExpectedStripeCharge:
    """Read the expected Stripe charge from a ledger receipt."""
    ref = (receipt.channel_target_ref or "").strip()
    payment_intent_id = ref if ref.startswith("pi_") else None
    charge_id = ref if ref.startswith("ch_") else None
    if ref and payment_intent_id is None and charge_id is None:
        payment_intent_id = ref
    currency = (receipt.amount_unit or "").strip() or "usd"
    return ExpectedStripeCharge(
        amount=normalize_amount(receipt.amount),
        currency=currency,
        payment_intent_id=payment_intent_id,
        charge_id=charge_id,
    )


def receipt_with_authority_outcome(
    receipt: ChannelReceipt,
    verdict: StripeReceiptVerdict,
) -> ChannelReceipt:
    """Copy the authority outcome onto the ledger receipt. Payload is ignored."""
    return replace(receipt, channel_succeeded=verdict.accepted)


def _mismatch_reason(
    expected: ExpectedStripeCharge, receipt: StripeReceipt
) -> str | None:
    try:
        same_amount = Decimal(normalize_amount(expected.amount)) == Decimal(
            normalize_amount(receipt.amount)
        )
    except (InvalidOperation, ValueError):
        return "amount_unreadable"
    if not same_amount:
        return "amount_mismatch"
    if receipt.currency.strip().lower() != expected.currency.strip().lower():
        return "currency_mismatch"
    expected_pi = (expected.payment_intent_id or "").strip()
    expected_charge = (expected.charge_id or "").strip()
    if not expected_pi and not expected_charge:
        return "missing_expected_id"
    receipt_pi = (receipt.payment_intent_id or "").strip()
    receipt_charge = (receipt.charge_id or "").strip()
    if expected_pi and receipt_pi != expected_pi:
        return "payment_intent_mismatch"
    if expected_charge and receipt_charge != expected_charge:
        return "charge_id_mismatch"
    if expected_pi and not receipt_pi:
        return "payment_intent_mismatch"
    if expected_charge and not receipt_charge:
        return "charge_id_mismatch"
    return None


class UnavailableStripeAuthority:
    """Fail-closed Stripe port used when no live channel authority is wired.

    Any ``spt_`` token is not treated as money success. Tests inject
    ``FakeStripeAuthority`` locally; the running app must not.
    """

    async def retrieve_receipt(self, payment_ref: str) -> StripeReceipt | None:
        del payment_ref
        return None

    async def charge_off_session(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        payment_method_id: str | None = None,
        shared_payment_token: str | None = None,
    ) -> StripeReceipt:
        del amount, currency, idempotency_key, payment_method_id, shared_payment_token
        raise StripeReceiptRejected("stripe_authority_unavailable")


class FakeStripeAuthority:
    """In-memory Stripe receipts. Honors idempotency keys. Does not call Stripe."""

    def __init__(self, *, default_status: str = STATUS_SUCCEEDED) -> None:
        self.default_status = default_status
        self.receipts: dict[str, StripeReceipt] = {}
        self._charges_by_key: dict[str, StripeReceipt] = {}
        self.charge_count = 0

    def seed(self, receipt: StripeReceipt) -> None:
        if receipt.payment_intent_id:
            self.receipts[receipt.payment_intent_id] = receipt
        if receipt.charge_id:
            self.receipts[receipt.charge_id] = receipt

    async def retrieve_receipt(self, payment_ref: str) -> StripeReceipt | None:
        return self.receipts.get(payment_ref.strip())

    async def charge_off_session(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        payment_method_id: str | None = None,
        shared_payment_token: str | None = None,
    ) -> StripeReceipt:
        key = idempotency_key.strip()
        if not key:
            raise ValueError("idempotency_key cannot be empty")
        existing = self._charges_by_key.get(key)
        if existing is not None:
            logger.info("stripe_off_session_idempotent_replay", idempotency_key=key)
            return existing
        saved_card = (payment_method_id or "").strip() or None
        token = (shared_payment_token or "").strip() or None
        if saved_card is None and token is None:
            raise StripeReceiptRejected(
                "off-session charge needs a saved card or a Shared Payment Token"
            )
        normalized = normalize_amount(amount)
        if Decimal(normalized) <= 0:
            raise ValueError("Stripe amount must be positive")

        self.charge_count += 1
        intent_id = f"pi_fake_{uuid4().hex[:16]}"
        charge_id = f"ch_fake_{uuid4().hex[:16]}"
        receipt = StripeReceipt(
            payment_intent_id=intent_id,
            charge_id=charge_id,
            amount=normalized,
            currency=currency.strip().lower(),
            status=self.default_status,
            payment_method_id=saved_card,
            shared_payment_token=token,
        )
        self._charges_by_key[key] = receipt
        self.seed(receipt)
        logger.info(
            "stripe_off_session_charged",
            idempotency_key=key,
            payment_intent_id=intent_id,
            status=receipt.status,
            amount=normalized,
            currency=receipt.currency,
        )
        return receipt


def channel_receipt_from_stripe(
    *,
    idempotency_key: str,
    stripe_receipt: StripeReceipt,
    direction: LedgerDirection = LedgerDirection.DEBIT,
    payment_task_id: str | None = None,
    task_id: str | None = None,
) -> ChannelReceipt:
    """Build a ledger receipt from an authority snapshot. Not yet success.

    The payment intent or charge id is both the target reference and the
    channel transaction id. The event id is derived from that reference
    so a later duplicate check cannot skip it.
    """
    ref = stripe_receipt.payment_intent_id or stripe_receipt.charge_id
    receipt = ChannelReceipt(
        idempotency_key=idempotency_key,
        channel=LedgerChannel.STRIPE,
        direction=direction,
        amount=stripe_receipt.amount,
        channel_succeeded=stripe_receipt.status.strip().lower() == STATUS_SUCCEEDED,
        payment_task_id=payment_task_id,
        task_id=task_id,
        billing_transaction_id=ref,
        channel_target_ref=ref,
        amount_unit=stripe_receipt.currency,
        channel_event_id=f"stripe:{ref}" if ref else None,
    )
    event_id = channel_event_id_for(receipt)
    if event_id is None:
        return receipt
    return replace(receipt, channel_event_id=event_id)
