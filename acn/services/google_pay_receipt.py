"""Google Pay receipt checks for the ACN ledger.

A payload arriving is not success. The Google Pay authority is asked
for its own record, and that record is accepted only when amount,
currency, payment id, and a succeeded status match the expected
charge. A payment still inside Google Pay stays pending.

This module does not call Google Pay, does not hold funds, and does
not write a second ledger. Debit stays on Google Pay / the wallet.
ACN only records the occurrence. No prior Google Pay client existed
in this repository; the port below is injectable and tests use the
fake.

Google Pay's public PaymentData object names ``tokenizationData.token``
and does not publish a receipt-status enum. The status labels on this
port (``succeeded``, ``pending``, ``failed``, ``refund_pending``,
``refund_completed``, ``refund_failed``) are ACN authority-port values,
not Google spec fields. Unknown statuses fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Protocol

import structlog

from ..core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    normalize_amount,
)

logger = structlog.get_logger(__name__)

# ACN authority-port labels. Not a published Google Pay status enum.
STATUS_SUCCEEDED = "succeeded"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_REFUND_PENDING = "refund_pending"
STATUS_REFUND_COMPLETED = "refund_completed"
STATUS_REFUND_FAILED = "refund_failed"

_PAYMENT_SUCCEEDED = frozenset({STATUS_SUCCEEDED})
_REFUND_SUCCEEDED = frozenset({STATUS_REFUND_COMPLETED})
_SUCCEEDED_STATUSES = _PAYMENT_SUCCEEDED | _REFUND_SUCCEEDED
_PENDING_STATUSES = frozenset({STATUS_PENDING, STATUS_REFUND_PENDING})
_FAILED_STATUSES = frozenset({STATUS_FAILED, STATUS_REFUND_FAILED})


class GooglePayReceiptRejected(ValueError):
    """The Google Pay receipt does not match the expected charge."""


class GooglePayReceiptUnchecked(RuntimeError):
    """A Google Pay receipt was offered without an authority to check it."""


class GooglePayRequiresConfirmation(RuntimeError):
    """The human is still in Google Pay. Not success and not failure."""

    def __init__(self, receipt: GooglePayReceipt) -> None:
        self.receipt = receipt
        super().__init__("Google Pay charge still requires the human in the wallet")


@dataclass(frozen=True, slots=True)
class GooglePayReceipt:
    """One payment or refund snapshot from the Google Pay authority."""

    payment_id: str
    amount: str
    currency: str
    status: str
    token: str | None = None


@dataclass(frozen=True, slots=True)
class ExpectedGooglePayCharge:
    """The charge a receipt must match before it can be accepted."""

    amount: str
    currency: str
    payment_id: str | None = None


@dataclass(frozen=True, slots=True)
class GooglePayReceiptVerdict:
    """Outcome of one receipt check. Pending is neither accepted nor failed."""

    accepted: bool
    pending: bool
    failed: bool
    reason: str
    receipt: GooglePayReceipt | None = None


class GooglePayChannelPort(Protocol):
    """Google Pay as the amount authority. Tests inject a fake. No live I/O.

    Debit happens in Google Pay / the wallet. ACN does not open a
    balance or a fund pool.
    """

    async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
        """Return the authority's own record for a Google Pay payment id."""
        ...

    async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
        """Return the authority's own record for a Google Pay refund id."""
        ...


def validate_google_pay_receipt(
    expected: ExpectedGooglePayCharge,
    receipt: GooglePayReceipt | None,
    *,
    kind: str = "payment",
) -> GooglePayReceiptVerdict:
    """Accept a receipt only when amount, currency, id, and status all match.

    Payment acceptance rejects ``refund_completed``. Refund acceptance
    rejects a payment ``succeeded`` status.
    """
    if receipt is None:
        return GooglePayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason="missing_receipt",
            receipt=None,
        )

    status = receipt.status.strip().lower()
    if status in _PENDING_STATUSES:
        return GooglePayReceiptVerdict(
            accepted=False,
            pending=True,
            failed=False,
            reason=status,
            receipt=receipt,
        )

    mismatch = _mismatch_reason(expected, receipt)
    if mismatch is not None:
        return GooglePayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason=mismatch,
            receipt=receipt,
        )

    succeeded = _REFUND_SUCCEEDED if kind == "refund" else _PAYMENT_SUCCEEDED
    if kind == "payment" and status in _REFUND_SUCCEEDED:
        return GooglePayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=True,
            reason="refund_status_on_payment",
            receipt=receipt,
        )
    if kind == "refund" and status in _PAYMENT_SUCCEEDED:
        return GooglePayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=True,
            reason="payment_status_on_refund",
            receipt=receipt,
        )
    if status in succeeded:
        return GooglePayReceiptVerdict(
            accepted=True,
            pending=False,
            failed=False,
            reason="matched",
            receipt=receipt,
        )

    failed = status in _FAILED_STATUSES or status not in _SUCCEEDED_STATUSES
    return GooglePayReceiptVerdict(
        accepted=False,
        pending=False,
        failed=failed,
        reason="status_not_succeeded",
        receipt=receipt,
    )


def expected_charge_from_receipt(receipt: ChannelReceipt) -> ExpectedGooglePayCharge:
    """Read the expected Google Pay charge from a ledger receipt."""
    payment_id = (receipt.billing_transaction_id or "").strip() or None
    if payment_id is None:
        payment_id = (receipt.channel_target_ref or "").strip() or None
    currency = (receipt.amount_unit or "").strip() or "usd"
    return ExpectedGooglePayCharge(
        amount=normalize_amount(receipt.amount),
        currency=currency,
        payment_id=payment_id,
    )


def receipt_with_authority_outcome(
    receipt: ChannelReceipt,
    verdict: GooglePayReceiptVerdict,
) -> ChannelReceipt:
    """Copy the authority outcome onto the ledger receipt. Payload is ignored."""
    return replace(receipt, channel_succeeded=verdict.accepted)


def _mismatch_reason(
    expected: ExpectedGooglePayCharge, receipt: GooglePayReceipt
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
    expected_id = (expected.payment_id or "").strip()
    if not expected_id:
        return "missing_expected_id"
    if receipt.payment_id.strip() != expected_id:
        return "payment_id_mismatch"
    return None


class UnavailableGooglePayChannel:
    """Fail-closed Google Pay port used when no live channel authority is wired.

    A caller-supplied payment id cannot mint a success receipt. Tests
    inject ``FakeGooglePayChannel`` locally; the running app must not.
    """

    async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
        del payment_id
        return None

    async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
        del refund_id
        return None


class FakeGooglePayChannel:
    """In-memory Google Pay receipts. Does not call Google Pay."""

    def __init__(self, *, default_status: str = STATUS_SUCCEEDED) -> None:
        self.default_status = default_status
        self.receipts: dict[str, GooglePayReceipt] = {}
        self.refunds: dict[str, GooglePayReceipt] = {}
        self.retrieve_count = 0
        self.retrieve_amount_override: str | None = None
        self.retrieve_payment_id_override: str | None = None
        self.retrieve_currency_override: str | None = None

    def seed(self, receipt: GooglePayReceipt) -> None:
        self.receipts[receipt.payment_id.strip()] = receipt

    def seed_refund(self, receipt: GooglePayReceipt) -> None:
        self.refunds[receipt.payment_id.strip()] = receipt

    async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
        self.retrieve_count += 1
        stored = self.receipts.get(payment_id.strip())
        return self._maybe_override(stored)

    async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
        self.retrieve_count += 1
        return self._maybe_override(self.refunds.get(refund_id.strip()))

    def _maybe_override(
        self, stored: GooglePayReceipt | None
    ) -> GooglePayReceipt | None:
        if stored is None:
            return None
        amount = self.retrieve_amount_override or stored.amount
        currency = self.retrieve_currency_override or stored.currency
        reported_id = self.retrieve_payment_id_override or stored.payment_id
        if (
            amount == stored.amount
            and currency == stored.currency
            and reported_id == stored.payment_id
        ):
            return stored
        return GooglePayReceipt(
            payment_id=reported_id,
            amount=amount,
            currency=currency,
            status=stored.status,
            token=stored.token,
        )


def channel_receipt_from_google_pay(
    *,
    idempotency_key: str,
    google_pay_receipt: GooglePayReceipt,
    direction: LedgerDirection = LedgerDirection.DEBIT,
    payment_task_id: str | None = None,
    task_id: str | None = None,
) -> ChannelReceipt:
    """Build a ledger receipt from an authority snapshot. Not yet success."""
    status = google_pay_receipt.status.strip().lower()
    return ChannelReceipt(
        idempotency_key=idempotency_key,
        channel=LedgerChannel.GOOGLE_PAY,
        direction=direction,
        amount=google_pay_receipt.amount,
        channel_succeeded=status in _SUCCEEDED_STATUSES,
        payment_task_id=payment_task_id,
        task_id=task_id,
        channel_target_ref=google_pay_receipt.payment_id,
        billing_transaction_id=google_pay_receipt.payment_id,
        amount_unit=google_pay_receipt.currency,
        channel_event_id=(
            f"google_pay:{google_pay_receipt.payment_id}"
            if google_pay_receipt.payment_id
            else None
        ),
    )
