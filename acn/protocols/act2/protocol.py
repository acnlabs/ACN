"""Settle an ACT 2.0 delegated authorization through the wallet layer.

A parsed payment token is not a successful payment. Alipay charges are
accepted only by the Alipay authority receipt check. Parking and
backfill stay on ``LedgerService``. Payment events stay on the AP2
``PaymentTask`` used by wallet dispute, Machine Payments Protocol,
Stripe receipts, and on-chain confirmation.

ACT 2.0 is authorization plus a channel. It does not create a separate
fund pool. Debit stays on Alipay. ACN records the flow only.

No prior Alipay client was found in this repository. Charges go through
the injectable ``AlipayChannelPort``. Tests use the fake. There is no
live Alipay network call here.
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
from acn.services.act2_grant_service import Act2GrantService
from acn.services.alipay_receipt import (
    AlipayChannelPort,
    AlipayChargeRejected,
    AlipayReceiptRejected,
    AlipayRequiresConfirmation,
    channel_receipt_from_alipay,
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
    bind_authority_receipt,
    bind_to_payment_task,
)

from .token import (
    Act2Authorization,
    Act2Rejected,
    parse_payment_token,
    unattended_charge_allowed,
)

logger = structlog.get_logger(__name__)

PROTOCOL_DISPLAY_NAME = "ACT 2.0"
SETTLEMENT_DESTINATION = "alipay"

SettlementVerdict = Literal["accepted", "pending", "failed", "parsed"]

_PENDING_REASONS = frozenset(
    {
        "user_confirmation_required",
        "first_bind_required",
        "WAIT_BUYER_PAY",
        "CREATE",
        "WAIT_BUYER_RECEIPT",
        "missing_delegation_id",
        "missing_validity_end_time",
        "missing_max_total_amount",
        "missing_times_limit",
        "grant_not_active",
        "grant_not_yet_valid",
        "grant_expired",
        "missing_acn_grant",
        "unsigned_acn_grant",
        "acn_grant_expired",
        "acn_grant_revoked",
        "acn_grant_wrong_scope",
        "acn_grant_agent_mismatch",
        "acn_grant_merchant_mismatch",
        "acn_grant_amount_mismatch",
        "acn_grant_currency_mismatch",
        "missing_alipay_authorization",
        "missing_alipay_agent_id",
    }
)


@dataclass(frozen=True, slots=True)
class Act2Settlement:
    """Wallet-layer outcome after token parse and Alipay authority check."""

    verdict: SettlementVerdict
    authorization: Act2Authorization | None
    payment_task: PaymentTask | None
    ledger_entry: LedgerEntry | None
    channel: LedgerChannel | None
    settlement_destination: str
    reason: str


class Act2Protocol:
    """ACT 2.0 sitting beside AP2. Parsing lives here. Acceptance is shared."""

    def __init__(
        self,
        *,
        ledger: LedgerService,
        payment_tasks: PaymentTaskManager,
        alipay: AlipayChannelPort | None = None,
        grants: Act2GrantService | None = None,
    ) -> None:
        self._ledger = ledger
        self._payment_tasks = payment_tasks
        self._alipay = alipay
        self._grants = grants

    def parse(self, payload: Mapping[str, Any] | None) -> Act2Authorization:
        """Parse a payment token. The parse itself is not payment success."""
        return parse_payment_token(payload)

    async def settle(
        self,
        *,
        token_payload: Mapping[str, Any] | None,
        amount: str,
        currency: str,
        payment_task_id: str,
        idempotency_key: str,
        out_trade_no: str | None = None,
        claimed_success: bool | None = None,
        now: datetime | None = None,
        spent_amount: str = "0",
        used_count: int = 0,
        unattended_grant_id: str | None = None,
    ) -> Act2Settlement:
        """Parse the token, then accept only through the wallet layer.

        ``claimed_success`` is ignored. A payload cannot override the
        Alipay authority. Unattended L2/L3 charge stays pending unless
        a signed ACN grant and a valid Alipay-side authorization both
        match this request. Caller-supplied ``spent_amount`` and
        ``used_count`` are ignored; limits use server-side counters.
        """
        del claimed_success
        del spent_amount
        del used_count
        moment = now or datetime.now(UTC)
        key = idempotency_key.strip()
        if not key:
            raise Act2Rejected("missing_idempotency_key")

        grant = self.parse(token_payload)
        task = await self._require_task(payment_task_id)
        stored = await self._ledger.get_entry(key)
        if stored is not None and stored.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise Act2Rejected("idempotency_key_conflict")
            if stored.direction is LedgerDirection.CREDIT:
                raise Act2Rejected("refund_entry_is_not_payment")
            if stored.channel is not LedgerChannel.ALIPAY:
                raise Act2Rejected("refund_entry_is_not_payment")
            task = await self._finalize_terminal_retry(
                grant=grant,
                stored=stored,
                payment_task_id=payment_task_id,
            )
            return Act2Settlement(
                verdict=(
                    "accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                authorization=grant,
                payment_task=task,
                ledger_entry=stored,
                channel=LedgerChannel.ALIPAY,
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
            raise Act2Rejected(str(exc)) from exc
        try:
            bind_to_payment_task(
                task,
                amount=amount,
                currency=currency,
                channel="alipay",
                recipient=task.recipient_wallet,
                order_id=grant.delegation_id,
            )
        except OrderBindingRejected as exc:
            return await self._fail_without_success(
                grant=grant,
                payment_task_id=payment_task_id,
                reason=str(exc),
            )
        amount = task.amount
        currency = task.currency
        await self._attach_event(
            task,
            status=PaymentTaskStatus.PAYMENT_PENDING,
            grant=grant,
            verdict="parsed",
        )

        server_spent, server_count = await self._server_usage(grant.delegation_id)
        gate = unattended_charge_allowed(
            grant,
            amount=amount,
            currency=currency,
            now=moment,
            spent_amount=server_spent,
            used_count=server_count,
        )
        if gate is not None:
            return await self._gate_outcome(
                grant=grant,
                payment_task_id=payment_task_id,
                reason=gate,
            )

        grant_id = (unattended_grant_id or "").strip() or _payload_grant_id(
            token_payload
        )
        acn_block = await self._acn_grant_block(
            grant_id=grant_id,
            grant=grant,
            task=task,
            amount=amount,
            currency=currency,
            now=moment,
        )
        if acn_block is not None:
            return await self._gate_outcome(
                grant=grant,
                payment_task_id=payment_task_id,
                reason=acn_block,
            )

        if self._alipay is None:
            raise Act2Rejected("alipay_channel_required")

        try:
            await occupy_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
        except PaymentChargeOccupied as exc:
            raise Act2Rejected(str(exc)) from exc

        try:
            charged = await self._alipay.charge_delegated(
                amount=normalize_amount(amount),
                currency=currency.strip().upper(),
                idempotency_key=key,
                delegation_id=grant.delegation_id or "",
                agreement_no=grant.agreement_no,
                payment_proof=grant.payment_proof,
                out_trade_no=out_trade_no,
                times_limit=grant.times_limit,
                max_total_amount=grant.max_total_amount,
            )
        except AlipayChargeRejected as exc:
            reason = str(exc) or "alipay_charge_rejected"
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, key
            )
            return await self._fail_without_success(
                grant=grant,
                payment_task_id=payment_task_id,
                reason=reason,
            )

        try:
            bind_authority_receipt(
                task,
                amount=charged.amount,
                currency=charged.currency,
                channel="alipay",
            )
        except OrderBindingRejected as exc:
            return await self._fail_without_success(
                grant=grant,
                payment_task_id=payment_task_id,
                reason=str(exc),
            )
        receipt = channel_receipt_from_alipay(
            idempotency_key=key,
            alipay_receipt=charged,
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
        )
        # Payload success bits are discarded by LedgerService.
        receipt = _force_payload_claim(receipt, claimed=True)
        return await self._park_and_backfill(
            grant=grant,
            receipt=receipt,
            payment_task_id=payment_task_id,
            payment_ref=charged.trade_no,
            now=moment,
        )

    async def _acn_grant_block(
        self,
        *,
        grant_id: str,
        grant: Act2Authorization,
        task: PaymentTask,
        amount: str,
        currency: str,
        now: datetime,
    ) -> str | None:
        """Cross-check the signed ACN grant against this unattended request."""
        if self._grants is None:
            return "missing_acn_grant"
        if not (grant.agent_id or "").strip():
            return "missing_alipay_agent_id"
        return await self._grants.unattended_block_reason(
            grant_id,
            agent_id=task.buyer_agent,
            merchant_id=task.seller_agent,
            amount=amount,
            currency=currency,
            alipay_agent_id=grant.agent_id,
            now=now,
        )

    async def _gate_outcome(
        self,
        *,
        grant: Act2Authorization,
        payment_task_id: str,
        reason: str,
    ) -> Act2Settlement:
        pending = reason in _PENDING_REASONS
        status = (
            PaymentTaskStatus.PAYMENT_PENDING
            if pending
            else PaymentTaskStatus.PAYMENT_FAILED
        )
        verdict: SettlementVerdict = "pending" if pending else "failed"
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=status,
            grant=grant,
            verdict=verdict,
        )
        logger.info(
            "act2_unattended_charge_blocked",
            payment_task_id=payment_task_id,
            reason=reason,
            verdict=verdict,
            authorization_level=grant.authorization_level,
        )
        return Act2Settlement(
            verdict=verdict,
            authorization=grant,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.ALIPAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _fail_without_success(
        self,
        *,
        grant: Act2Authorization,
        payment_task_id: str,
        reason: str,
    ) -> Act2Settlement:
        task = await self._attach_event(
            await self._require_task(payment_task_id),
            status=PaymentTaskStatus.PAYMENT_FAILED,
            grant=grant,
            verdict="failed",
        )
        return Act2Settlement(
            verdict="failed",
            authorization=grant,
            payment_task=task,
            ledger_entry=None,
            channel=LedgerChannel.ALIPAY,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _park_and_backfill(
        self,
        *,
        grant: Act2Authorization,
        receipt: ChannelReceipt,
        payment_task_id: str,
        payment_ref: str | None,
        now: datetime,
    ) -> Act2Settlement:
        try:
            parked = await self._ledger.note_receipt_arrived(receipt, now=now)
        except AlipayRequiresConfirmation:
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_PENDING,
                grant=grant,
                verdict="pending",
                payment_ref=payment_ref,
            )
            logger.info(
                "act2_alipay_requires_confirmation",
                payment_task_id=payment_task_id,
                trade_no=payment_ref,
            )
            return Act2Settlement(
                verdict="pending",
                authorization=grant,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.ALIPAY,
                settlement_destination=SETTLEMENT_DESTINATION,
                reason="user_confirmation_required",
            )
        except Exception as exc:
            if isinstance(exc, AlipayReceiptRejected):
                task = await self._attach_event(
                    await self._require_task(payment_task_id),
                    status=PaymentTaskStatus.PAYMENT_FAILED,
                    grant=grant,
                    verdict="failed",
                    payment_ref=payment_ref,
                )
                logger.info(
                    "act2_alipay_receipt_rejected",
                    payment_task_id=payment_task_id,
                    reason=str(exc),
                )
                return Act2Settlement(
                    verdict="failed",
                    authorization=grant,
                    payment_task=task,
                    ledger_entry=None,
                    channel=LedgerChannel.ALIPAY,
                    settlement_destination=SETTLEMENT_DESTINATION,
                    reason=str(exc),
                )
            raise

        filled = await self._ledger.backfill_from_receipt(receipt, now=now)
        if filled.status is LedgerEntryStatus.SUCCEEDED:
            task_status = PaymentTaskStatus.PAYMENT_CONFIRMED
            verdict: SettlementVerdict = "accepted"
            reason = "authority_accepted"
            if self._grants is not None and grant.delegation_id:
                await self._grants.record_delegation_usage(
                    grant.delegation_id,
                    filled.amount,
                    transaction_id=(
                        filled.billing_transaction_id or filled.idempotency_key
                    ),
                )
        elif filled.status is LedgerEntryStatus.FAILED:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, receipt.idempotency_key
            )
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
            grant=grant,
            verdict=verdict,
            payment_ref=payment_ref,
        )
        logger.info(
            "act2_settled",
            payment_task_id=payment_task_id,
            verdict=verdict,
            ledger_status=filled.status.value,
            parked_status=parked.status.value,
            destination=SETTLEMENT_DESTINATION,
        )
        return Act2Settlement(
            verdict=verdict,
            authorization=grant,
            payment_task=task,
            ledger_entry=filled,
            channel=receipt.channel,
            settlement_destination=SETTLEMENT_DESTINATION,
            reason=reason,
        )

    async def _server_usage(self, delegation_id: str | None) -> tuple[str, int]:
        if self._grants is None:
            return "0", 0
        return await self._grants.delegation_usage(delegation_id or "")

    async def _finalize_terminal_retry(
        self,
        *,
        grant: Act2Authorization,
        stored: LedgerEntry,
        payment_task_id: str,
    ) -> PaymentTask:
        """Re-enter usage and task status after a terminal ledger row."""
        current = await self._require_task(payment_task_id)
        stored_delegation = str(
            (current.task_metadata or {}).get("delegation_id") or ""
        ).strip()
        if stored_delegation and grant.delegation_id != stored_delegation:
            raise Act2Rejected("delegation_mismatch")
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            usage_id = stored_delegation or grant.delegation_id
            if self._grants is not None and usage_id:
                await self._grants.record_delegation_usage(
                    usage_id,
                    stored.amount,
                    transaction_id=(
                        stored.billing_transaction_id or stored.idempotency_key
                    ),
                )
            keep_status = current.status
            if keep_status not in {
                PaymentTaskStatus.PAYMENT_RELEASED,
                PaymentTaskStatus.TASK_COMPLETED,
                PaymentTaskStatus.REFUNDED,
            }:
                keep_status = PaymentTaskStatus.PAYMENT_CONFIRMED
            return await self._attach_event(
                current,
                status=keep_status,
                grant=grant,
                verdict="accepted",
                payment_ref=stored.billing_transaction_id,
            )
        return current

    async def _require_task(self, payment_task_id: str) -> PaymentTask:
        task = await self._payment_tasks.get_task(payment_task_id)
        if task is None:
            raise Act2Rejected("payment_task_not_found")
        return task

    async def _attach_event(
        self,
        task: PaymentTask,
        *,
        status: PaymentTaskStatus,
        grant: Act2Authorization,
        verdict: str,
        payment_ref: str | None = None,
    ) -> PaymentTask:
        metadata = {
            "protocol": PROTOCOL_DISPLAY_NAME,
            "protocol_module": "acn.protocols.act2",
            "authorization_level": grant.authorization_level,
            "delegation_id": grant.delegation_id,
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
            raise Act2Rejected("payment_task_not_found")
        stored.task_metadata = {**stored.task_metadata, **metadata}
        if payment_ref:
            stored.payment_id = payment_ref
        await self._payment_tasks._save_task(stored)
        reloaded = await self._payment_tasks.get_task(stored.task_id)
        return reloaded or stored


def _payload_grant_id(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    raw = payload.get("acn_grant_id")
    if raw is None:
        return ""
    return str(raw).strip()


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
    )
