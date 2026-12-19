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
from acn.services.payment_order_binding import (
    OrderBindingRejected,
    bind_authority_receipt,
    bind_to_payment_task,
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
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=PaymentTaskStatus.PAYMENT_PENDING,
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
            )
        except OrderBindingRejected as exc:
            return await self._fail_without_success(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason=str(exc),
            )
        stored = await self._ledger.get_entry(key)
        if stored is not None and stored.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise UcpRejected("idempotency_key_conflict")
            return UcpSettlement(
                verdict=(
                    "accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                discovery=None,
                checkout=checkout,
                after_sales=None,
                payment_task=task,
                ledger_entry=stored,
                channel=LedgerChannel.GOOGLE_PAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=(
                    "authority_accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "authority_failed"
                ),
            )
        await self._attach_event(
            task,
            status=PaymentTaskStatus.PAYMENT_PENDING,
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

        authority = await self._google_pay.retrieve_receipt(pay_id)
        if authority is None:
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
        )
        return await self._park_and_backfill(
            checkout=checkout,
            after_sales=None,
            receipt=receipt,
            payment_task_id=payment_task_id,
            payment_ref=pay_id,
            now=moment,
            confirm_original=True,
        )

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
        original_status = original.status
        await self._attach_event(
            original,
            status=PaymentTaskStatus.PAYMENT_PENDING
            if original_status
            not in {
                PaymentTaskStatus.PAYMENT_CONFIRMED,
                PaymentTaskStatus.PAYMENT_FAILED,
            }
            else original_status,
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            verdict="parsed",
        )

        if after_sales.status == ADJUSTMENT_PENDING:
            return await self._after_sales_pending(
                after_sales=after_sales,
                payment_task_id=payment_task_id,
                original_status=original_status,
                reason="after_sales_pending",
            )
        if after_sales.status == ADJUSTMENT_FAILED:
            task = await self._restore_original_status(
                payment_task_id,
                original_status,
                after_sales=after_sales,
                verdict="failed",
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
        authority = await self._google_pay.retrieve_refund(rid)
        if authority is None or authority.status.strip().lower() in {
            STATUS_REFUND_PENDING,
            "pending",
        }:
            return await self._after_sales_pending(
                after_sales=after_sales,
                payment_task_id=payment_task_id,
                original_status=original_status,
                reason="after_sales_pending",
            )

        amount = after_sales.amount or authority.amount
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
        )
        result = await self._park_and_backfill(
            checkout=None,
            after_sales=after_sales,
            receipt=receipt,
            payment_task_id=payment_task_id,
            payment_ref=rid,
            now=moment,
            confirm_original=False,
        )
        await self._restore_original_status(
            payment_task_id,
            original_status,
            after_sales=after_sales,
            verdict=result.verdict,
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
        status = (
            PaymentTaskStatus.PAYMENT_FAILED
            if failed
            else PaymentTaskStatus.PAYMENT_PENDING
        )
        verdict: SettlementVerdict = "failed" if failed else "pending"
        task = await self._attach_event(
            await self._require_task(payment_task_id),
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
    ) -> UcpSettlement:
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=PaymentTaskStatus.PAYMENT_FAILED,
            discovery=None,
            checkout=checkout,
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
    ) -> UcpSettlement:
        task = await self._restore_original_status(
            payment_task_id,
            original_status
            if original_status is PaymentTaskStatus.PAYMENT_CONFIRMED
            else PaymentTaskStatus.PAYMENT_PENDING,
            after_sales=after_sales,
            verdict="pending",
        )
        if original_status is PaymentTaskStatus.PAYMENT_CONFIRMED:
            # After-sales must not rewrite a confirmed original payment
            # into a new success, and must not flip it to failed.
            pass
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
    ) -> UcpSettlement:
        try:
            parked = await self._ledger.note_receipt_arrived(receipt, now=now)
        except GooglePayRequiresConfirmation:
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_PENDING,
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                verdict="pending",
                payment_ref=payment_ref,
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
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_FAILED
                if confirm_original
                else PaymentTaskStatus.PAYMENT_PENDING,
                discovery=None,
                checkout=checkout,
                after_sales=after_sales,
                verdict="failed",
                payment_ref=payment_ref,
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

        filled = await self._ledger.backfill_from_receipt(receipt, now=now)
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
            task_status = PaymentTaskStatus.PAYMENT_PENDING

        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=task_status,
            discovery=None,
            checkout=checkout,
            after_sales=after_sales,
            verdict=verdict,
            payment_ref=payment_ref,
        )
        logger.info(
            "ucp_settled",
            payment_task_id=payment_task_id,
            verdict=verdict,
            ledger_status=filled.status.value,
            parked_status=parked.status.value,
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

    async def _require_task(self, payment_task_id: str) -> PaymentTask:
        task = await self._payment_tasks.get_task(payment_task_id)
        if task is None:
            raise UcpRejected("payment_task_not_found")
        return task

    async def _restore_original_status(
        self,
        payment_task_id: str,
        status: PaymentTaskStatus,
        *,
        after_sales: UcpAfterSales,
        verdict: str,
    ) -> PaymentTask:
        return await self._attach_event(
            await self._require_task(payment_task_id),
            status=status,
            discovery=None,
            checkout=None,
            after_sales=after_sales,
            verdict=verdict,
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
        updated = await self._payment_tasks.update_task_status(
            task.task_id,
            status,
            metadata=metadata,
        )
        stored = await self._payment_tasks.get_task(updated.task_id)
        if stored is None:
            raise UcpRejected("payment_task_not_found")
        stored.task_metadata = {**stored.task_metadata, **metadata}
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
