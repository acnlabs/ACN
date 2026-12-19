"""Alipay receipt checks for the ACN ledger.

A payload arriving is not success. The Alipay authority is asked for
its own record, and that record is accepted only when amount, currency,
Alipay trade/payment id, and a succeeded status match the expected
charge. ``WAIT_BUYER_PAY`` stays pending: it is neither success nor
failure.

This module does not call Alipay, does not hold funds, and does not
write a second ledger. Debit stays on Alipay. ACN only records the
occurrence. No prior Alipay client existed in this repository; the
port below is injectable and tests use the fake.

Published status names used here:
- ACT 2.0 PSD-PAY-A402 transaction states ``WAIT_BUYER_PAY``,
  ``WAIT_SELLER_FULFILLMENT``, ``TRADE_FINISHED``, ``TRADE_CLOSED``
  https://www.act-protocol.com/documentation/payment
- Alipay trade query ``TRADE_SUCCESS`` (classic Alipay acquiring)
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
    normalize_amount,
)

logger = structlog.get_logger(__name__)

STATUS_TRADE_SUCCESS = "TRADE_SUCCESS"
STATUS_TRADE_FINISHED = "TRADE_FINISHED"
STATUS_WAIT_SELLER_FULFILLMENT = "WAIT_SELLER_FULFILLMENT"
STATUS_WAIT_BUYER_PAY = "WAIT_BUYER_PAY"
STATUS_CREATE = "CREATE"
STATUS_TRADE_CLOSED = "TRADE_CLOSED"
STATUS_WAIT_BUYER_RECEIPT = "WAIT_BUYER_RECEIPT"

_SUCCEEDED_STATUSES = frozenset(
    {
        STATUS_TRADE_SUCCESS,
        STATUS_TRADE_FINISHED,
        STATUS_WAIT_SELLER_FULFILLMENT,
    }
)
_PENDING_STATUSES = frozenset(
    {
        STATUS_WAIT_BUYER_PAY,
        STATUS_CREATE,
        STATUS_WAIT_BUYER_RECEIPT,
    }
)
_FAILED_STATUSES = frozenset({STATUS_TRADE_CLOSED})


class AlipayReceiptRejected(ValueError):
    """The Alipay receipt does not match the expected charge."""


class AlipayReceiptUnchecked(RuntimeError):
    """An Alipay receipt was offered without an authority to check it."""


class AlipayRequiresConfirmation(RuntimeError):
    """User confirmation is still required. Not success and not failure."""

    def __init__(self, receipt: AlipayReceipt) -> None:
        self.receipt = receipt
        super().__init__("Alipay charge still requires user confirmation")


class AlipayChargeRejected(ValueError):
    """The Alipay channel refused the charge."""


@dataclass(frozen=True, slots=True)
class AlipayReceipt:
    """One trade snapshot from the Alipay authority."""

    trade_no: str
    amount: str
    currency: str
    status: str
    out_trade_no: str | None = None
    payment_proof: str | None = None


@dataclass(frozen=True, slots=True)
class ExpectedAlipayCharge:
    """The charge a receipt must match before it can be accepted."""

    amount: str
    currency: str
    trade_no: str | None = None


@dataclass(frozen=True, slots=True)
class AlipayReceiptVerdict:
    """Outcome of one receipt check. Pending is neither accepted nor failed."""

    accepted: bool
    pending: bool
    failed: bool
    reason: str
    receipt: AlipayReceipt | None = None


class AlipayChannelPort(Protocol):
    """Alipay as the amount authority. Tests inject a fake. No live I/O.

    Debit happens on Alipay. ACN does not open a balance or a fund pool.
    """

    async def retrieve_receipt(self, trade_no: str) -> AlipayReceipt | None:
        """Return the authority's own record for an Alipay trade number."""
        ...

    async def charge_delegated(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        delegation_id: str,
        agreement_no: str | None = None,
        payment_proof: str | None = None,
        out_trade_no: str | None = None,
        times_limit: int | None = None,
        max_total_amount: str | None = None,
    ) -> AlipayReceipt:
        """Charge inside a still-valid delegated grant. No raw account."""
        ...


def validate_alipay_receipt(
    expected: ExpectedAlipayCharge,
    receipt: AlipayReceipt | None,
) -> AlipayReceiptVerdict:
    """Accept a receipt only when amount, currency, id, and status all match."""
    if receipt is None:
        return AlipayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason="missing_receipt",
            receipt=None,
        )

    status = receipt.status.strip().upper()
    if status in _PENDING_STATUSES:
        return AlipayReceiptVerdict(
            accepted=False,
            pending=True,
            failed=False,
            reason=status,
            receipt=receipt,
        )

    mismatch = _mismatch_reason(expected, receipt)
    if mismatch is not None:
        return AlipayReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason=mismatch,
            receipt=receipt,
        )

    if status in _SUCCEEDED_STATUSES:
        return AlipayReceiptVerdict(
            accepted=True,
            pending=False,
            failed=False,
            reason="matched",
            receipt=receipt,
        )

    failed = status in _FAILED_STATUSES or status not in _SUCCEEDED_STATUSES
    return AlipayReceiptVerdict(
        accepted=False,
        pending=False,
        failed=failed,
        reason="status_not_succeeded",
        receipt=receipt,
    )


def expected_charge_from_receipt(receipt: ChannelReceipt) -> ExpectedAlipayCharge:
    """Read the expected Alipay charge from a ledger receipt."""
    trade_no = (receipt.billing_transaction_id or "").strip() or None
    if trade_no is None:
        trade_no = (receipt.channel_target_ref or "").strip() or None
    currency = (receipt.amount_unit or "").strip() or "CNY"
    return ExpectedAlipayCharge(
        amount=normalize_amount(receipt.amount),
        currency=currency,
        trade_no=trade_no,
    )


def receipt_with_authority_outcome(
    receipt: ChannelReceipt,
    verdict: AlipayReceiptVerdict,
) -> ChannelReceipt:
    """Copy the authority outcome onto the ledger receipt. Payload is ignored."""
    return replace(receipt, channel_succeeded=verdict.accepted)


def _mismatch_reason(
    expected: ExpectedAlipayCharge, receipt: AlipayReceipt
) -> str | None:
    try:
        same_amount = Decimal(normalize_amount(expected.amount)) == Decimal(
            normalize_amount(receipt.amount)
        )
    except (InvalidOperation, ValueError):
        return "amount_unreadable"
    if not same_amount:
        return "amount_mismatch"
    if receipt.currency.strip().upper() != expected.currency.strip().upper():
        return "currency_mismatch"
    expected_id = (expected.trade_no or "").strip()
    if not expected_id:
        return "missing_expected_id"
    if receipt.trade_no.strip() != expected_id:
        return "trade_no_mismatch"
    return None


class UnavailableAlipayChannel:
    """Fail-closed Alipay port used when no live channel authority is wired.

    Self-reported delegation fields cannot mint a success receipt. Tests
    inject ``FakeAlipayChannel`` locally; the running app must not.
    """

    async def retrieve_receipt(self, trade_no: str) -> AlipayReceipt | None:
        del trade_no
        return None

    async def charge_delegated(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        delegation_id: str,
        agreement_no: str | None = None,
        payment_proof: str | None = None,
        out_trade_no: str | None = None,
        times_limit: int | None = None,
        max_total_amount: str | None = None,
    ) -> AlipayReceipt:
        del (
            amount,
            currency,
            idempotency_key,
            delegation_id,
            agreement_no,
            payment_proof,
            out_trade_no,
            times_limit,
            max_total_amount,
        )
        raise AlipayChargeRejected("alipay_channel_unavailable")


class FakeAlipayChannel:
    """In-memory Alipay receipts. Honors idempotency keys. Does not call Alipay."""

    def __init__(self, *, default_status: str = STATUS_TRADE_SUCCESS) -> None:
        self.default_status = default_status
        self.receipts: dict[str, AlipayReceipt] = {}
        self._charges_by_key: dict[str, AlipayReceipt] = {}
        self._spent_by_delegation: dict[str, Decimal] = {}
        self._count_by_delegation: dict[str, int] = {}
        self.charge_count = 0
        self.retrieve_amount_override: str | None = None
        self.retrieve_trade_no_override: str | None = None
        self.retrieve_currency_override: str | None = None

    def seed(self, receipt: AlipayReceipt) -> None:
        self.receipts[receipt.trade_no.strip()] = receipt

    async def retrieve_receipt(self, trade_no: str) -> AlipayReceipt | None:
        stored = self.receipts.get(trade_no.strip())
        if stored is None:
            return None
        amount = self.retrieve_amount_override or stored.amount
        currency = self.retrieve_currency_override or stored.currency
        reported_id = self.retrieve_trade_no_override or stored.trade_no
        if (
            amount == stored.amount
            and currency == stored.currency
            and reported_id == stored.trade_no
        ):
            return stored
        return AlipayReceipt(
            trade_no=reported_id,
            amount=amount,
            currency=currency,
            status=stored.status,
            out_trade_no=stored.out_trade_no,
            payment_proof=stored.payment_proof,
        )

    async def charge_delegated(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        delegation_id: str,
        agreement_no: str | None = None,
        payment_proof: str | None = None,
        out_trade_no: str | None = None,
        times_limit: int | None = None,
        max_total_amount: str | None = None,
    ) -> AlipayReceipt:
        key = idempotency_key.strip()
        if not key:
            raise ValueError("idempotency_key cannot be empty")
        existing = self._charges_by_key.get(key)
        if existing is not None:
            logger.info("alipay_delegated_idempotent_replay", idempotency_key=key)
            return existing
        grant = delegation_id.strip()
        if not grant:
            raise AlipayChargeRejected("delegated charge needs a delegation_id")
        instrument = (agreement_no or "").strip() or (payment_proof or "").strip()
        if not instrument:
            raise AlipayChargeRejected(
                "delegated charge needs agreement_no or payment_proof"
            )
        normalized = normalize_amount(amount)
        charge_amount = Decimal(normalized)
        if charge_amount <= 0:
            raise ValueError("Alipay amount must be positive")

        used_count = self._count_by_delegation.get(grant, 0)
        if times_limit is not None and used_count >= times_limit:
            raise AlipayChargeRejected("times_limit_exceeded")
        spent = self._spent_by_delegation.get(grant, Decimal("0"))
        if max_total_amount is not None:
            cap = Decimal(normalize_amount(max_total_amount))
            if spent + charge_amount > cap:
                raise AlipayChargeRejected("max_total_amount_exceeded")

        self.charge_count += 1
        trade_no = f"2026fake{uuid4().hex[:16]}"
        receipt = AlipayReceipt(
            trade_no=trade_no,
            amount=normalized,
            currency=currency.strip().upper(),
            status=self.default_status,
            out_trade_no=(out_trade_no or "").strip() or None,
            payment_proof=(payment_proof or "").strip() or None,
        )
        self._charges_by_key[key] = receipt
        self.seed(receipt)
        if receipt.status.strip().upper() in _SUCCEEDED_STATUSES:
            self._count_by_delegation[grant] = used_count + 1
            self._spent_by_delegation[grant] = spent + charge_amount
        logger.info(
            "alipay_delegated_charged",
            idempotency_key=key,
            trade_no=trade_no,
            status=receipt.status,
            amount=normalized,
            currency=receipt.currency,
            delegation_id=grant,
        )
        return receipt


def channel_receipt_from_alipay(
    *,
    idempotency_key: str,
    alipay_receipt: AlipayReceipt,
    direction: LedgerDirection = LedgerDirection.DEBIT,
    payment_task_id: str | None = None,
    task_id: str | None = None,
) -> ChannelReceipt:
    """Build a ledger receipt from an authority snapshot. Not yet success."""
    status = alipay_receipt.status.strip().upper()
    return ChannelReceipt(
        idempotency_key=idempotency_key,
        channel=LedgerChannel.ALIPAY,
        direction=direction,
        amount=alipay_receipt.amount,
        channel_succeeded=status in _SUCCEEDED_STATUSES,
        payment_task_id=payment_task_id,
        task_id=task_id,
        channel_target_ref=alipay_receipt.trade_no,
        billing_transaction_id=alipay_receipt.trade_no,
        amount_unit=alipay_receipt.currency,
    )
