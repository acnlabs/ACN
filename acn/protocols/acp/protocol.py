"""Settle an ACP checkout through the wallet layer.

A parsed checkout token is not a successful payment. The main path
requires the human to click Buy and confirm the order, address, and
payment. After that authorization, Stripe receipts are accepted only
by the existing Stripe receipt check. Parking and backfill stay on
``LedgerService``. Payment events stay on the AP2 ``PaymentTask``.

ACP is OpenAI + Stripe checkout. It is not ACT 2.0 and it is not AP2.
Stripe money settles on Stripe. ACN does not hold it.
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
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_service import LedgerService
from acn.services.payment_charge_guard import (
    PaymentAlreadyCharged,
    PaymentChargeOccupied,
    PaymentIdentityConflict,
    PaymentNotChargeable,
    bind_charge_identity,
    occupy_payment_charge,
    refuse_if_already_paid,
    release_payment_charge,
)
from acn.services.payment_order_binding import (
    OrderBindingRejected,
    bind_authority_receipt,
    bind_to_payment_task,
    merge_task_metadata,
)
from acn.services.stripe_receipt import (
    StripeReceipt,
    StripeReceiptAuthority,
    StripeReceiptRejected,
    StripeRequiresAction,
    UnavailableStripeAuthority,
    channel_receipt_from_stripe,
)

from .checkout import (
    AcpCheckout,
    AcpRejected,
    human_checkout_pending_reason,
    parse_checkout_token,
)

logger = structlog.get_logger(__name__)

PROTOCOL_DISPLAY_NAME = "ACP"
SETTLEMENT_DESTINATION = "merchant_stripe_balance"

SettlementVerdict = Literal["accepted", "pending", "failed", "parsed"]

_PENDING_REASONS = frozenset(
    {
        "human_confirmation_required",
        "address_confirmation_required",
        "requires_action",
        "ready_for_payment",
        "in_progress",
        "complete_in_progress",
        "completed",
        "retrieve_only",
    }
)
_FAILED_REASONS = frozenset({"canceled", "expired", "unknown_status"})


@dataclass(frozen=True, slots=True)
class AcpSettlement:
    """Wallet-layer outcome after checkout parse and Stripe authority check."""

    verdict: SettlementVerdict
    checkout: AcpCheckout | None
    payment_task: PaymentTask | None
    ledger_entry: LedgerEntry | None
    channel: LedgerChannel | None
    settlement_destination: str
    reason: str


class AcpProtocol:
    """ACP sitting beside AP2. Parsing lives here. Acceptance is shared Stripe."""

    def __init__(
        self,
        *,
        ledger: LedgerService,
        payment_tasks: PaymentTaskManager,
        stripe_authority: StripeReceiptAuthority | None = None,
    ) -> None:
        self._ledger = ledger
        self._payment_tasks = payment_tasks
        self._stripe_authority = stripe_authority

    def parse(self, payload: Mapping[str, Any] | None) -> AcpCheckout:
        """Parse a checkout token. The parse itself is not payment success."""
        return parse_checkout_token(payload)

    async def settle(
        self,
        *,
        checkout_payload: Mapping[str, Any] | None,
        payment_task_id: str,
        idempotency_key: str,
        human_confirmed: bool = False,
        payment_intent_id: str | None = None,
        charge_id: str | None = None,
        payment_method_id: str | None = None,
        claimed_success: bool | None = None,
        now: datetime | None = None,
    ) -> AcpSettlement:
        """Parse the checkout token, then accept only through the wallet layer.

        ``claimed_success`` is ignored. A payload cannot override the
        Stripe authority. ``human_confirmed`` is an ACN gate, not an
        ACP field: until it is true, this method does not charge.
        """
        del claimed_success
        moment = now or datetime.now(UTC)
        key = idempotency_key.strip()
        if not key:
            raise AcpRejected("missing_idempotency_key")

        checkout = self.parse(checkout_payload)
        task = await self._require_task(payment_task_id)
        try:
            await refuse_if_already_paid(
                self._ledger, task, idempotency_key=key
            )
        except (PaymentAlreadyCharged, PaymentNotChargeable) as exc:
            raise AcpRejected(str(exc)) from exc
        stored_session = str(
            (task.task_metadata or {}).get("checkout_session_id") or ""
        ).strip()
        if stored_session and stored_session != checkout.checkout_session_id:
            await self._note_rejected_identity(
                payment_task_id,
                "rejected_checkout_session_id",
                checkout.checkout_session_id,
            )
            raise AcpRejected("payment_identity_conflict")
        try:
            bind_to_payment_task(
                task,
                amount=checkout.amount,
                currency=checkout.currency,
                channel="stripe",
                order_id=checkout.order_id or checkout.checkout_session_id,
            )
        except OrderBindingRejected as exc:
            failed_status = task.status
            if task.status not in {
                PaymentTaskStatus.PAYMENT_CONFIRMED,
                PaymentTaskStatus.PAYMENT_RELEASED,
                PaymentTaskStatus.TASK_COMPLETED,
            }:
                failed_status = PaymentTaskStatus.PAYMENT_FAILED
            failed = await self._attach_event(
                task,
                status=failed_status,
                checkout=checkout,
                verdict="failed",
            )
            return AcpSettlement(
                verdict="failed",
                checkout=checkout,
                payment_task=failed,
                ledger_entry=None,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=str(exc),
            )

        existing = await self._ledger_terminal(
            key, checkout=checkout, payment_task_id=payment_task_id
        )
        if existing is not None:
            return existing

        gate = human_checkout_pending_reason(
            checkout,
            human_confirmed=human_confirmed,
        )
        payment_ref = (payment_intent_id or charge_id or "").strip() or None
        will_charge = gate is None or (gate == "retrieve_only" and bool(payment_ref))
        if will_charge and (
            self._stripe_authority is None
            or isinstance(self._stripe_authority, UnavailableStripeAuthority)
        ):
            raise AcpRejected("stripe_authority_unavailable")

        if gate == "retrieve_only":
            if not payment_ref:
                return await self._gate_outcome(
                    checkout=checkout,
                    payment_task_id=payment_task_id,
                    reason="retrieve_only",
                )
        elif gate is not None:
            return await self._gate_outcome(
                checkout=checkout,
                payment_task_id=payment_task_id,
                reason=gate,
            )

        if self._stripe_authority is None:
            raise AcpRejected("stripe_authority_required")

        try:
            await bind_charge_identity(
                self._payment_tasks.redis,
                payment_task_id,
                key,
                checkout.checkout_session_id,
            )
            acquired = await occupy_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
        except (PaymentChargeOccupied, PaymentIdentityConflict) as exc:
            raise AcpRejected(str(exc)) from exc
        if not acquired:
            existing = await self._ledger_terminal(
                key, checkout=checkout, payment_task_id=payment_task_id
            )
            if existing is not None:
                return existing
            current = await self._require_task(payment_task_id)
            return AcpSettlement(
                verdict="pending",
                checkout=checkout,
                payment_task=current,
                ledger_entry=None,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="payment_charge_in_progress",
            )
        fresh = await self._require_task(payment_task_id)
        try:
            await refuse_if_already_paid(
                self._ledger, fresh, idempotency_key=key
            )
        except (PaymentAlreadyCharged, PaymentNotChargeable) as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise AcpRejected(str(exc)) from exc
        await self._attach_event(
            fresh,
            status=PaymentTaskStatus.PAYMENT_PENDING,
            checkout=checkout,
            verdict="parsed",
        )

        charge_key = key
        try:
            charged = await self._stripe_credential(
                checkout=checkout,
                amount=task.amount,
                currency=task.currency,
                idempotency_key=charge_key,
                payment_ref=payment_ref,
                payment_method_id=payment_method_id,
                retrieve_only=gate == "retrieve_only",
            )
        except StripeRequiresAction as exc:
            return await self._pending_requires_action(
                checkout=checkout,
                payment_task_id=payment_task_id,
                payment_ref=exc.receipt.payment_intent_id or exc.receipt.charge_id,
            )
        except StripeReceiptRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise AcpRejected(str(exc) or "stripe_charge_rejected") from exc
        except AcpRejected:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise

        try:
            bind_authority_receipt(
                task,
                amount=charged.amount,
                currency=charged.currency,
                channel="stripe",
                order_id=checkout.order_id or checkout.checkout_session_id,
            )
        except OrderBindingRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            failed = await self._attach_event(
                task,
                status=PaymentTaskStatus.PAYMENT_FAILED,
                checkout=checkout,
                verdict="failed",
            )
            return AcpSettlement(
                verdict="failed",
                checkout=checkout,
                payment_task=failed,
                ledger_entry=None,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=str(exc),
            )

        receipt = channel_receipt_from_stripe(
            idempotency_key=key,
            stripe_receipt=charged,
            direction=LedgerDirection.DEBIT,
            payment_task_id=payment_task_id,
        )
        receipt = ChannelReceipt(
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=receipt.direction,
            amount=task.amount,
            channel_succeeded=receipt.channel_succeeded,
            payment_task_id=payment_task_id,
            billing_transaction_id=receipt.billing_transaction_id,
            channel_target_ref=receipt.channel_target_ref,
            amount_unit=task.currency.strip().lower(),
            task_id=receipt.task_id,
            account_identifier=receipt.account_identifier,
            channel_event_id=receipt.channel_event_id,
        )
        receipt = _force_payload_claim(receipt, claimed=True)
        try:
            settled = await self._park_and_backfill(
                checkout=checkout,
                receipt=receipt,
                payment_task_id=payment_task_id,
                payment_ref=charged.payment_intent_id or charged.charge_id,
                now=moment,
            )
        except LedgerChannelEventConflict as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            raise AcpRejected(str(exc)) from exc
        if settled.verdict == "failed":
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
        return settled

    async def _stripe_credential(
        self,
        *,
        checkout: AcpCheckout,
        amount: str,
        currency: str,
        idempotency_key: str,
        payment_ref: str | None,
        payment_method_id: str | None,
        retrieve_only: bool = False,
    ) -> StripeReceipt:
        assert self._stripe_authority is not None
        if payment_ref:
            retrieved = await self._stripe_authority.retrieve_receipt(payment_ref)
            if retrieved is None:
                raise AcpRejected("missing_stripe_receipt")
            return retrieved
        if retrieve_only:
            raise AcpRejected("retrieve_only")
        token = checkout.payment_token
        saved_card = (payment_method_id or "").strip() or None
        return await self._stripe_authority.charge_off_session(
            amount=amount,
            currency=currency,
            idempotency_key=idempotency_key,
            payment_method_id=saved_card,
            shared_payment_token=None if saved_card else token,
        )

    async def _gate_outcome(
        self,
        *,
        checkout: AcpCheckout,
        payment_task_id: str,
        reason: str,
    ) -> AcpSettlement:
        failed = reason in _FAILED_REASONS
        pending = reason in _PENDING_REASONS or not failed
        if failed:
            status = PaymentTaskStatus.PAYMENT_FAILED
            verdict: SettlementVerdict = "failed"
        else:
            status = PaymentTaskStatus.PAYMENT_PENDING
            verdict = "pending"
            pending = True
        del pending
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=status,
            checkout=checkout,
            verdict=verdict,
        )
        logger.info(
            "acp_human_checkout_blocked",
            payment_task_id=payment_task_id,
            reason=reason,
            verdict=verdict,
            checkout_session_id=checkout.checkout_session_id,
        )
        return AcpSettlement(
            verdict=verdict,
            checkout=checkout,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.STRIPE,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _pending_requires_action(
        self,
        *,
        checkout: AcpCheckout,
        payment_task_id: str,
        payment_ref: str | None,
    ) -> AcpSettlement:
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=PaymentTaskStatus.PAYMENT_PENDING,
            checkout=checkout,
            verdict="pending",
            payment_ref=payment_ref,
        )
        return AcpSettlement(
            verdict="pending",
            checkout=checkout,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.STRIPE,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason="requires_action",
        )

    async def _park_and_backfill(
        self,
        *,
        checkout: AcpCheckout,
        receipt: ChannelReceipt,
        payment_task_id: str,
        payment_ref: str | None,
        now: datetime,
    ) -> AcpSettlement:
        try:
            parked = await self._ledger.note_receipt_arrived(receipt, now=now)
        except StripeRequiresAction:
            return await self._pending_requires_action(
                checkout=checkout,
                payment_task_id=payment_task_id,
                payment_ref=payment_ref,
            )
        except StripeReceiptRejected as exc:
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_FAILED,
                checkout=checkout,
                verdict="failed",
                payment_ref=payment_ref,
            )
            logger.info(
                "acp_stripe_receipt_rejected",
                payment_task_id=payment_task_id,
                reason=str(exc),
            )
            return AcpSettlement(
                verdict="failed",
                checkout=checkout,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason=str(exc),
            )

        filled = await self._ledger.backfill_from_receipt(receipt, now=now)
        if filled.status is LedgerEntryStatus.SUCCEEDED:
            task_status = PaymentTaskStatus.PAYMENT_CONFIRMED
            verdict: SettlementVerdict = "accepted"
            reason = "authority_accepted"
        elif filled.status is LedgerEntryStatus.FAILED:
            task_status = PaymentTaskStatus.PAYMENT_FAILED
            verdict = "failed"
            reason = "authority_failed"
        else:
            task_status = PaymentTaskStatus.PAYMENT_PENDING
            verdict = "pending"
            reason = filled.status.value

        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=task_status,
            checkout=checkout,
            verdict=verdict,
            payment_ref=payment_ref,
        )
        logger.info(
            "acp_settled",
            payment_task_id=payment_task_id,
            verdict=verdict,
            ledger_status=filled.status.value,
            parked_status=parked.status.value,
            destination=SETTLEMENT_DESTINATION,
        )
        return AcpSettlement(
            verdict=verdict,
            checkout=checkout,
            payment_task=task,
            ledger_entry=filled,
            channel=receipt.channel,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _ledger_terminal(
        self,
        key: str,
        *,
        checkout: AcpCheckout,
        payment_task_id: str,
    ) -> AcpSettlement | None:
        stored = await self._ledger.get_entry(key)
        if stored is None:
            return None
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise AcpRejected("idempotency_key_conflict")
            if stored.direction is LedgerDirection.CREDIT:
                raise AcpRejected("refund_entry_is_not_payment")
            task = await self._require_task(payment_task_id)
            stored_session = str(
                (task.task_metadata or {}).get("checkout_session_id") or ""
            ).strip()
            if stored_session and stored_session != checkout.checkout_session_id:
                raise AcpRejected("payment_identity_conflict")
            return AcpSettlement(
                verdict="accepted",
                checkout=checkout,
                payment_task=task,
                ledger_entry=stored,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="authority_accepted",
            )
        if stored.status is LedgerEntryStatus.FAILED:
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise AcpRejected("idempotency_key_conflict")
            task = await self._require_task(payment_task_id)
            return AcpSettlement(
                verdict="failed",
                checkout=checkout,
                payment_task=task,
                ledger_entry=stored,
                channel=LedgerChannel.STRIPE,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="authority_failed",
            )
        return None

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
            raise AcpRejected("payment_task_not_found")
        return task

    async def _attach_event(
        self,
        task: PaymentTask,
        *,
        status: PaymentTaskStatus,
        checkout: AcpCheckout,
        verdict: str,
        payment_ref: str | None = None,
    ) -> PaymentTask:
        metadata = {
            "protocol": PROTOCOL_DISPLAY_NAME,
            "protocol_module": "acn.protocols.acp",
            "checkout_session_id": checkout.checkout_session_id,
            "checkout_status": checkout.status,
            "handshake_verdict": verdict,
            "settlement_destination": SETTLEMENT_DESTINATION,
        }
        updated = await self._payment_tasks.update_task_status(
            task.task_id,
            status,
            metadata=metadata,
        )
        stored = await self._payment_tasks.get_task(updated.task_id)
        if stored is None:
            raise AcpRejected("payment_task_not_found")
        stored.task_metadata = merge_task_metadata(stored.task_metadata, metadata)
        if payment_ref:
            stored.payment_id = payment_ref
        await self._payment_tasks._save_task(stored)
        reloaded = await self._payment_tasks.get_task(stored.task_id)
        return reloaded or stored


def _force_payload_claim(receipt: ChannelReceipt, *, claimed: bool) -> ChannelReceipt:
    """Keep a claimed success bit on the payload. Authority still decides."""
    return ChannelReceipt(
        idempotency_key=receipt.idempotency_key,
        channel=receipt.channel,
        direction=receipt.direction,
        amount=receipt.amount,
        channel_succeeded=claimed,
        custody_account_id=receipt.custody_account_id,
        payment_task_id=receipt.payment_task_id,
        billing_transaction_id=receipt.billing_transaction_id,
        task_id=receipt.task_id,
        channel_target_ref=receipt.channel_target_ref,
        amount_unit=receipt.amount_unit,
        account_identifier=receipt.account_identifier,
        channel_event_id=receipt.channel_event_id,
    )
