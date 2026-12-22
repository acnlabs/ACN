"""Settle a UCP checkout through the wallet layer.

A discovered offer is not a successful payment. Production checkout
keeps the customer inside Google Pay. After the human completes
Google Pay, acceptance uses a Google Pay authority receipt that
matches amount, currency, and payment id. Parking and backfill stay
on ``LedgerService``. Payment events stay on the AP2 ``PaymentTask``.

UCP is Google retail discovery and after-sales. Shopify is a UCP
participant; production checkout on Google surfaces stays in Google
Pay. After-sales does not mark the original payment succeeded.

No prior Google Pay client was found in this repository. Receipts go
through the injectable ``GooglePayChannelPort``. Tests use the fake.
There is no live Google Pay network call here. Google Pay money stays
on Google Pay / the wallet. ACN does not hold it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import structlog

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    normalize_amount,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.google_pay_receipt import (
    STATUS_REFUND_PENDING,
    GooglePayChannelPort,
    GooglePayReceiptRejected,
    GooglePayRequiresConfirmation,
    channel_receipt_from_google_pay,
)
from acn.services.ledger_service import LedgerService
from acn.services.payment_charge_guard import (
    PaymentAlreadyCharged,
    PaymentChargeOccupied,
    PaymentNotChargeable,
    occupy_payment_charge,
    refuse_if_already_paid,
    release_payment_charge,
)
from acn.services.payment_order_binding import (
    OrderBindingRejected,
    amounts_match,
    bind_authority_receipt,
    bind_refund_to_original_payment,
    bind_to_payment_task,
    merge_task_metadata,
    remaining_refundable_amount,
)
from acn.services.payment_refund_guard import (
    RefundCapacityExceeded,
    release_refund_capacity,
    reserve_refund_capacity,
)

from .discovery import (
    ADJUSTMENT_FAILED,
    ADJUSTMENT_PENDING,
    UcpAfterSales,
    UcpCheckout,
    UcpDiscovery,
    UcpRejected,
    checkout_pending_reason,
    parse_after_sales,
    parse_checkout,
    parse_discovery,
)

logger = structlog.get_logger(__name__)

PROTOCOL_DISPLAY_NAME = "UCP"
SETTLEMENT_DESTINATION = "google_pay"

SettlementVerdict = Literal["accepted", "pending", "failed", "parsed"]

_PENDING_REASONS = frozenset(
    {
        "discovery_is_not_payment",
        "human_in_google_pay",
        "pending",
        "refund_pending",
        "after_sales_pending",
    }
)
_PAID_TASK_STATUSES = frozenset(
    {
        PaymentTaskStatus.PAYMENT_CONFIRMED,
        PaymentTaskStatus.TASK_IN_PROGRESS,
        PaymentTaskStatus.TASK_COMPLETED,
        PaymentTaskStatus.PAYMENT_RELEASED,
        PaymentTaskStatus.IN_PROGRESS,
    }
)


@dataclass(frozen=True, slots=True)
class UcpSettlement:
    """Wallet-layer outcome after UCP parse and Google Pay authority check."""

    verdict: SettlementVerdict
    discovery: UcpDiscovery | None
    checkout: UcpCheckout | None
    after_sales: UcpAfterSales | None
    payment_task: PaymentTask | None
    ledger_entry: LedgerEntry | None
    channel: LedgerChannel | None
    settlement_destination: str
    reason: str


class UcpProtocol:
    """UCP sitting beside AP2. Parsing lives here. Acceptance is Google Pay."""

    def __init__(
        self,
        *,
        ledger: LedgerService,
        payment_tasks: PaymentTaskManager,
        google_pay: GooglePayChannelPort | None = None,
    ) -> None:
        self._ledger = ledger
        self._payment_tasks = payment_tasks
        self._google_pay = google_pay

    def parse_offer(self, payload: Mapping[str, Any] | None) -> UcpDiscovery:
        """Parse retail discovery. The parse itself is not payment success."""
        return parse_discovery(payload)

    def parse(self, payload: Mapping[str, Any] | None) -> UcpCheckout:
        """Parse a checkout intent. The parse itself is not payment success."""
        return parse_checkout(payload)

    async def settle_discovery(
        self,
        *,
        discovery_payload: Mapping[str, Any] | None,
        payment_task_id: str,
        claimed_success: bool | None = None,
    ) -> UcpSettlement:
        """Record discovery on the PaymentTask. Discovery is not payment."""
        del claimed_success
        discovery = self.parse_offer(discovery_payload)
        current = await self._require_task(payment_task_id)
        # Discovery writes catalog metadata only. A confirmed payment
        # must not be downgraded back to pending.
        status = current.status
        if status is PaymentTaskStatus.CREATED:
            status = PaymentTaskStatus.PAYMENT_PENDING
        task = await self._attach_event(
            current,
            status=status,
            discovery=discovery,
            checkout=None,
            after_sales=None,
            verdict="pending",
        )
        logger.info(
            "ucp_discovery_is_not_payment",
            payment_task_id=payment_task_id,
            product_count=len(discovery.product_ids),
        )
        return UcpSettlement(
            verdict="pending",
            discovery=discovery,
            checkout=None,
            after_sales=None,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.GOOGLE_PAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason="discovery_is_not_payment",
        )

    async def settle(
        self,
        *,
        checkout_payload: Mapping[str, Any] | None,
        payment_task_id: str,
        idempotency_key: str,
        payment_id: str,
        human_completed: bool = False,
        claimed_success: bool | None = None,
        now: datetime | None = None,
    ) -> UcpSettlement:
        """Parse checkout, then accept only a matching Google Pay receipt.

        ``claimed_success`` is ignored. A payload cannot override the
        Google Pay authority. Until the human finishes Google Pay,
        status stays pending.
        """
        del claimed_success
        moment = now or datetime.now(UTC)
        key = idempotency_key.strip()
        if not key:
            raise UcpRejected("missing_idempotency_key")
        pay_id = payment_id.strip()
        if not pay_id:
            raise UcpRejected("missing_payment_id")

        checkout = self.parse(checkout_payload)
        task = await self._require_task(payment_task_id)
        try:
            bind_to_payment_task(
                task,
                amount=checkout.amount,
                currency=checkout.currency,
                channel="google_pay",
                order_id=checkout.checkout_id,
            )
        except OrderBindingRejected as exc:
            if str(exc) == "order_mismatch":
                await self._note_rejected_identity(
                    payment_task_id,
                    "rejected_checkout_id",
                    checkout.checkout_id,
                )
                fresh = await self._require_task(payment_task_id)
                return UcpSettlement(
                    verdict="failed",
                    discovery=None,
                    checkout=checkout,
                    after_sales=None,
                    payment_task=fresh,
                    ledger_entry=None,
                    channel=LedgerChannel.GOOGLE_PAY,
                    settlement_destination=SETTLEMENT_DESTINATION,
                    reason=str(exc),
                )
            return await self._fail_without_success(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason=str(exc),
                persist_checkout=False,
            )
        stored = await self._ledger.get_entry(key)
        if stored is not None and stored.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise UcpRejected("idempotency_key_conflict")
            if stored.direction is LedgerDirection.CREDIT:
                raise UcpRejected("refund_entry_is_not_payment")
            repaired = task
            if stored.status is LedgerEntryStatus.SUCCEEDED:
                repaired = await self._attach_event(
                    task,
                    status=self._status_without_downgrade(
                        task.status, PaymentTaskStatus.PAYMENT_CONFIRMED
                    ),
                    discovery=None,
                    checkout=checkout,
                    after_sales=None,
                    verdict="accepted",
                    payment_ref=(
                        stored.billing_transaction_id or stored.channel_target_ref
                    ),
                )
            return UcpSettlement(
                verdict=(
                    "accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                discovery=None,
                checkout=checkout,
                after_sales=None,
                payment_task=repaired,
                ledger_entry=stored,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=(
                    "authority_accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "authority_failed"
                ),
            )
        try:
            await refuse_if_already_paid(
                self._ledger, task, idempotency_key=key
            )
        except (PaymentAlreadyCharged, PaymentNotChargeable) as exc:
            raise UcpRejected(str(exc)) from exc
        await self._attach_event(
            task,
            status=self._status_without_downgrade(task.status, PaymentTaskStatus.PAYMENT_PENDING),
            discovery=None,
            checkout=checkout,
            after_sales=None,
            verdict="parsed",
        )

        gate = checkout_pending_reason(checkout, human_completed=human_completed)
        if gate is not None:
            return await self._gate_outcome(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason=gate,
            )

        if self._google_pay is None:
            raise UcpRejected("google_pay_channel_required")
        try:
            await occupy_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
        except PaymentChargeOccupied as exc:
            raise UcpRejected(str(exc)) from exc

        authority = await self._google_pay.retrieve_receipt(pay_id)
        if authority is None:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            return await self._fail_without_success(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason="missing_receipt",
            )

        try:
            bind_authority_receipt(
                task,
                amount=authority.amount,
                currency=authority.currency,
                channel="google_pay",
            )
        except OrderBindingRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            return await self._fail_without_success(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason=str(exc),
            )
        receipt = channel_receipt_from_google_pay(
            idempotency_key=key,
            google_pay_receipt=authority,
            direction=LedgerDirection.DEBIT,
            payment_task_id=payment_task_id,
        )
        receipt = ChannelReceipt(
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=receipt.direction,
            amount=normalize_amount(task.amount),
            channel_succeeded=True,
            payment_task_id=payment_task_id,
            billing_transaction_id=pay_id,
            channel_target_ref=pay_id,
            amount_unit=task.currency.strip().lower(),
            channel_event_id=f"google_pay:{pay_id}",
        )
        try:
            return await self._park_and_backfill(
                checkout=checkout,
                after_sales=None,
                receipt=receipt,
                payment_task_id=payment_task_id,
                payment_ref=pay_id,
                now=moment,
                confirm_original=True,
                order_amount=normalize_amount(task.amount),
            )
        except Exception:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise

    async def settle_after_sales(
        self,
        *,
        order_payload: Mapping[str, Any] | None,
        payment_task_id: str,
        idempotency_key: str,
        refund_id: str,
        claimed_success: bool | None = None,
        now: datetime | None = None,
    ) -> UcpSettlement:
        """Parse a refund/return. Do not mark the original payment succeeded.

        The refund stays pending until the Google Pay authority confirms
        it. A payload ``completed`` bit cannot override that authority.
        """
        del claimed_success
        moment = now or datetime.now(UTC)
        key = idempotency_key.strip()
        if not key:
            raise UcpRejected("missing_idempotency_key")
        rid = refund_id.strip()
        if not rid:
            raise UcpRejected("missing_refund_id")

        after_sales = parse_after_sales(order_payload)
        original = await self._require_task(payment_task_id)
        self._bind_after_sales_order(original, after_sales)
        original_status = original.status
        original_payment = await self._require_original_payment(original)
        remaining = await self._remaining_refundable(
            payment_task_id=payment_task_id,
            original_amount=original_payment.amount,
            current_key=key,
        )
        stored_refund = await self._ledger.get_entry(key)
        if stored_refund is not None and stored_refund.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if (
                stored_refund.payment_task_id
                and stored_refund.payment_task_id != payment_task_id
            ):
                raise UcpRejected("idempotency_key_conflict")
            if stored_refund.direction is not LedgerDirection.CREDIT:
                raise UcpRejected("payment_entry_is_not_refund")
            stored = await self._restore_original_status(
                payment_task_id,
                original_status,
                after_sales=after_sales,
                verdict=(
                    "accepted"
                    if stored_refund.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                original_payment=original_payment,
            )
            return UcpSettlement(
                verdict=(
                    "accepted"
                    if stored_refund.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                discovery=None,
                checkout=None,
                after_sales=after_sales,
                payment_task=stored,
                ledger_entry=stored_refund,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=(
                    "authority_accepted"
                    if stored_refund.status is LedgerEntryStatus.SUCCEEDED
                    else "authority_failed"
                ),
            )

        await self._attach_event(
            original,
            status=original_status,
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            verdict="parsed",
            original_payment=original_payment,
        )

        if after_sales.status == ADJUSTMENT_PENDING:
            return await self._after_sales_pending(
                after_sales=after_sales,
                payment_task_id=payment_task_id,
                original_status=original_status,
                reason="after_sales_pending",
                original_payment=original_payment,
            )
        if after_sales.status == ADJUSTMENT_FAILED:
            task = await self._restore_original_status(
                payment_task_id,
                original_status,
                after_sales=after_sales,
                verdict="failed",
                original_payment=original_payment,
            )
            return UcpSettlement(
                verdict="failed",
                discovery=None,
                checkout=None,
                after_sales=after_sales,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="authority_failed",
            )

        if self._google_pay is None:
            raise UcpRejected("google_pay_channel_required")
        reserve_amount = after_sales.amount or remaining
        try:
            bind_refund_to_original_payment(
                original,
                refund_amount=reserve_amount,
                currency=after_sales.currency,
                remaining_amount=remaining,
                channel="google_pay",
            )
        except OrderBindingRejected as exc:
            raise UcpRejected(str(exc)) from exc
        try:
            await reserve_refund_capacity(
                self._payment_tasks.redis,
                payment_task_id,
                key,
                amount=reserve_amount,
                original_amount=original_payment.amount,
            )
        except RefundCapacityExceeded as exc:
            raise UcpRejected(str(exc)) from exc
        authority = await self._google_pay.retrieve_refund(rid)
        if authority is None or authority.status.strip().lower() in {
            STATUS_REFUND_PENDING,
            "pending",
        }:
            await release_refund_capacity(
                self._payment_tasks.redis, payment_task_id, key
            )
            return await self._after_sales_pending(
                after_sales=after_sales,
                payment_task_id=payment_task_id,
                original_status=original_status,
                reason="after_sales_pending",
                original_payment=original_payment,
            )

        amount = after_sales.amount or authority.amount
        if after_sales.amount and not amounts_match(after_sales.amount, authority.amount):
            await release_refund_capacity(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise UcpRejected("amount_mismatch")
        if authority.currency.strip().lower() != after_sales.currency:
            await release_refund_capacity(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise UcpRejected("currency_mismatch")
        try:
            bind_refund_to_original_payment(
                original,
                refund_amount=amount,
                currency=after_sales.currency,
                remaining_amount=remaining,
                channel="google_pay",
            )
        except OrderBindingRejected as exc:
            await release_refund_capacity(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise UcpRejected(str(exc)) from exc
        receipt = channel_receipt_from_google_pay(
            idempotency_key=key,
            google_pay_receipt=authority,
            direction=LedgerDirection.CREDIT,
            payment_task_id=payment_task_id,
        )
        receipt = ChannelReceipt(
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=LedgerDirection.CREDIT,
            amount=normalize_amount(amount),
            channel_succeeded=True,
            payment_task_id=payment_task_id,
            billing_transaction_id=rid,
            channel_target_ref=rid,
            amount_unit=after_sales.currency,
            channel_event_id=f"google_pay:{rid}",
        )
        result = await self._park_and_backfill(
            checkout=None,
            after_sales=after_sales,
            receipt=receipt,
            payment_task_id=payment_task_id,
            payment_ref=rid,
            now=moment,
            confirm_original=False,
            preserve_status=original_status,
            original_payment=original_payment,
            order_amount=normalize_amount(original_payment.amount),
        )
        await self._restore_original_status(
            payment_task_id,
            original_status,
            after_sales=after_sales,
            verdict=result.verdict,
            original_payment=original_payment,
        )
        stored = await self._require_task(payment_task_id)
        return UcpSettlement(
            verdict=result.verdict,
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            payment_task=stored,
            ledger_entry=result.ledger_entry,
            channel=result.channel,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=result.reason,
        )

    async def _gate_outcome(
        self,
        *,
        checkout: UcpCheckout,
        payment_task_id: str,
        reason: str,
    ) -> UcpSettlement:
        failed = reason == "canceled"
        current = await self._require_task(payment_task_id)
        status = self._status_without_downgrade(
            current.status,
            (PaymentTaskStatus.PAYMENT_FAILED if failed else PaymentTaskStatus.PAYMENT_PENDING),
        )
        verdict: SettlementVerdict = "failed" if failed else "pending"
        task = await self._attach_event(
            current,
            status=status,
            discovery=None,
            checkout=checkout,
            after_sales=None,
            verdict=verdict,
        )
        logger.info(
            "ucp_human_checkout_blocked",
            payment_task_id=payment_task_id,
            reason=reason,
            verdict=verdict,
            checkout_id=checkout.checkout_id,
        )
        return UcpSettlement(
            verdict=verdict,
            discovery=None,
            checkout=checkout,
            after_sales=None,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.GOOGLE_PAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _fail_without_success(
        self,
        *,
        checkout: UcpCheckout,
        payment_task_id: str,
        reason: str,
        persist_checkout: bool = True,
    ) -> UcpSettlement:
        current = await self._require_task(payment_task_id)
        task = await self._attach_event(
            current,
            status=self._status_without_downgrade(current.status, PaymentTaskStatus.PAYMENT_FAILED),
            discovery=None,
            checkout=checkout if persist_checkout else None,
            after_sales=None,
            verdict="failed",
        )
        return UcpSettlement(
            verdict="failed",
            discovery=None,
            checkout=checkout,
            after_sales=None,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.GOOGLE_PAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _after_sales_pending(
        self,
        *,
        after_sales: UcpAfterSales,
        payment_task_id: str,
        original_status: PaymentTaskStatus,
        reason: str,
        original_payment: LedgerEntry | None = None,
    ) -> UcpSettlement:
        task = await self._restore_original_status(
            payment_task_id,
            original_status,
            after_sales=after_sales,
            verdict="pending",
            original_payment=original_payment,
        )
        logger.info(
            "ucp_after_sales_pending",
            payment_task_id=payment_task_id,
            adjustment_id=after_sales.adjustment_id,
            reason=reason,
        )
        return UcpSettlement(
            verdict="pending",
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.GOOGLE_PAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _park_and_backfill(
        self,
        *,
        checkout: UcpCheckout | None,
        after_sales: UcpAfterSales | None,
        receipt: ChannelReceipt,
        payment_task_id: str,
        payment_ref: str | None,
        now: datetime,
        confirm_original: bool,
        order_amount: str,
        preserve_status: PaymentTaskStatus | None = None,
        original_payment: LedgerEntry | None = None,
    ) -> UcpSettlement:
        pending_status = (
            preserve_status
            if preserve_status is not None
            else PaymentTaskStatus.PAYMENT_PENDING
        )
        try:
            filled = await self._ledger.book_within_order_cap(
                receipt,
                order_amount=order_amount,
                now=now,
            )
        except GooglePayRequiresConfirmation:
            current = await self._require_task(payment_task_id)
            task = await self._attach_event(
                current,
                status=self._status_without_downgrade(current.status, pending_status),
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                verdict="pending",
                payment_ref=payment_ref,
                original_payment=original_payment,
            )
            return UcpSettlement(
                verdict="pending",
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="human_in_google_pay",
            )
        except GooglePayReceiptRejected as exc:
            failed_status = (
                PaymentTaskStatus.PAYMENT_FAILED
                if confirm_original
                else pending_status
            )
            current = await self._require_task(payment_task_id)
            task = await self._attach_event(
                current,
                status=self._status_without_downgrade(current.status, failed_status),
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                verdict="failed",
                payment_ref=payment_ref,
                original_payment=original_payment,
            )
            return UcpSettlement(
                verdict="failed",
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=str(exc),
            )

        if filled.status is LedgerEntryStatus.SUSPENDED:
            current = await self._require_task(payment_task_id)
            logger.info(
                "ucp_order_cap_held",
                payment_task_id=payment_task_id,
                idempotency_key=filled.idempotency_key,
                direction=filled.direction.value,
            )
            return UcpSettlement(
                verdict="pending",
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                payment_task=current,
                ledger_entry=filled,
                channel=receipt.channel,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="order_cap_manual_review",
            )
        if filled.status is LedgerEntryStatus.SUCCEEDED:
            verdict: SettlementVerdict = "accepted"
            reason = "authority_accepted"
            task_status = (
                PaymentTaskStatus.PAYMENT_CONFIRMED
                if confirm_original
                else PaymentTaskStatus.PAYMENT_PENDING
            )
        elif filled.status is LedgerEntryStatus.FAILED:
            verdict = "failed"
            reason = "authority_failed"
            task_status = (
                PaymentTaskStatus.PAYMENT_FAILED
                if confirm_original
                else PaymentTaskStatus.PAYMENT_PENDING
            )
        else:
            verdict = "pending"
            reason = filled.status.value
            task_status = pending_status

        if not confirm_original and preserve_status is not None:
            task_status = preserve_status

        current = await self._require_task(payment_task_id)
        task_status = self._status_without_downgrade(current.status, task_status)
        task = await self._attach_event(
            current,
            status=task_status,
            discovery=None,
            checkout=checkout,
            after_sales=after_sales,
            verdict=verdict,
            payment_ref=payment_ref,
            original_payment=original_payment,
        )
        logger.info(
            "ucp_settled",
            payment_task_id=payment_task_id,
            verdict=verdict,
            ledger_status=filled.status.value,
            destination=SETTLEMENT_DESTINATION,
        )
        return UcpSettlement(
            verdict=verdict,
            discovery=None,
            checkout=checkout,
            after_sales=after_sales,
            payment_task=task,
            ledger_entry=filled,
            channel=receipt.channel,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    def _status_without_downgrade(
        self,
        current: PaymentTaskStatus,
        desired: PaymentTaskStatus,
    ) -> PaymentTaskStatus:
        """Keep a confirmed payment. Discovery already follows this rule."""
        if current in _PAID_TASK_STATUSES:
            return current
        return desired

    async def _note_rejected_identity(
        self,
        payment_task_id: str,
        field: str,
        value: str,
    ) -> None:
        task = await self._require_task(payment_task_id)
        task.task_metadata = {**task.task_metadata, field: value}
        await self._payment_tasks._save_task(task)

    async def _require_task(self, payment_task_id: str) -> PaymentTask:
        task = await self._payment_tasks.get_task(payment_task_id)
        if task is None:
            raise UcpRejected("payment_task_not_found")
        return task

    async def _require_original_payment(self, task: PaymentTask) -> LedgerEntry:
        """Return the succeeded debit that this refund must bind to."""
        if task.status not in _PAID_TASK_STATUSES:
            raise UcpRejected("refund_requires_paid_task")
        rows = await self._ledger.list_by_payment_task_id(task.task_id)
        original: LedgerEntry | None = None
        pay_id = (task.payment_id or "").strip()
        if pay_id:
            booked = await self._ledger.get_by_channel_event_id(f"google_pay:{pay_id}")
            if (
                booked is not None
                and booked.direction is LedgerDirection.DEBIT
                and booked.status is LedgerEntryStatus.SUCCEEDED
                and booked.payment_task_id == task.task_id
            ):
                original = booked
        if original is None:
            for row in rows:
                if (
                    row.direction is LedgerDirection.DEBIT
                    and row.status is LedgerEntryStatus.SUCCEEDED
                    and row.channel is LedgerChannel.GOOGLE_PAY
                ):
                    original = row
                    break
        if original is None:
            raise UcpRejected("original_payment_not_found")
        return original

    async def _remaining_refundable(
        self,
        *,
        payment_task_id: str,
        original_amount: str,
        current_key: str,
    ) -> str:
        rows = await self._ledger.list_by_payment_task_id(payment_task_id)
        refunded = Decimal("0")
        for row in rows:
            if row.idempotency_key == current_key:
                continue
            if row.direction is not LedgerDirection.CREDIT:
                continue
            if row.status not in {
                LedgerEntryStatus.SUCCEEDED,
                LedgerEntryStatus.AWAITING_RECEIPT,
                LedgerEntryStatus.RECEIPT_UNFILLED,
            }:
                continue
            try:
                refunded += Decimal(normalize_amount(row.amount))
            except (InvalidOperation, ValueError) as exc:
                raise UcpRejected("amount_unreadable") from exc
        return remaining_refundable_amount(
            original_amount=original_amount,
            already_refunded=format(refunded, "f"),
        )

    def _bind_after_sales_order(
        self,
        task: PaymentTask,
        after_sales: UcpAfterSales,
    ) -> None:
        stored_checkout = str(task.task_metadata.get("checkout_id") or "").strip()
        if stored_checkout and stored_checkout != after_sales.checkout_id:
            raise UcpRejected("checkout_mismatch")
        try:
            bind_to_payment_task(
                task,
                amount=task.amount,
                currency=after_sales.currency,
                channel="google_pay",
                order_id=after_sales.checkout_id,
            )
        except OrderBindingRejected as exc:
            raise UcpRejected(str(exc)) from exc

    async def _restore_original_status(
        self,
        payment_task_id: str,
        status: PaymentTaskStatus,
        *,
        after_sales: UcpAfterSales,
        verdict: str,
        original_payment: LedgerEntry | None = None,
    ) -> PaymentTask:
        return await self._attach_event(
            await self._require_task(payment_task_id),
            status=status,
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            verdict=verdict,
            original_payment=original_payment,
        )

    async def _attach_event(
        self,
        task: PaymentTask,
        *,
        status: PaymentTaskStatus,
        discovery: UcpDiscovery | None,
        checkout: UcpCheckout | None,
        after_sales: UcpAfterSales | None,
        verdict: str,
        payment_ref: str | None = None,
        original_payment: LedgerEntry | None = None,
    ) -> PaymentTask:
        metadata: dict[str, Any] = {
            "protocol": PROTOCOL_DISPLAY_NAME,
            "protocol_module": "acn.protocols.ucp",
            "handshake_verdict": verdict,
            "settlement_destination": SETTLEMENT_DESTINATION,
        }
        if discovery is not None:
            metadata["product_ids"] = list(discovery.product_ids)
        if checkout is not None:
            metadata["checkout_id"] = checkout.checkout_id
            metadata["checkout_status"] = checkout.status
        if after_sales is not None:
            metadata["order_id"] = after_sales.order_id
            metadata["adjustment_id"] = after_sales.adjustment_id
            metadata["adjustment_type"] = after_sales.adjustment_type
            metadata["adjustment_status"] = after_sales.status
            if original_payment is not None:
                metadata["original_payment_idempotency_key"] = (
                    original_payment.idempotency_key
                )
                metadata["original_payment_id"] = (
                    original_payment.billing_transaction_id
                    or original_payment.channel_target_ref
                )
        updated = await self._payment_tasks.update_task_status(
            task.task_id,
            status,
            metadata=metadata,
        )
        stored = await self._payment_tasks.get_task(updated.task_id)
        if stored is None:
            raise UcpRejected("payment_task_not_found")
        stored.task_metadata = merge_task_metadata(stored.task_metadata, metadata)
        if payment_ref and after_sales is None:
            stored.payment_id = payment_ref
        elif payment_ref and after_sales is not None:
            stored.task_metadata = {
                **stored.task_metadata,
                "after_sales_reference": payment_ref,
            }
        await self._payment_tasks._save_task(stored)
        reloaded = await self._payment_tasks.get_task(stored.task_id)
        return reloaded or stored
