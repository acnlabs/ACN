"""Settle a Machine Payments Protocol handshake through the wallet layer.

A parsed 402 challenge is not a successful payment. Stripe SPT charges
are accepted only by the existing Stripe receipt check. Tempo stablecoin
proofs are accepted only by the existing on-chain confirmation check.
Parking and backfill stay on ``LedgerService``. Payment events stay on
the AP2 ``PaymentTask`` used by wallet dispute.

This module is the Machine Payments Protocol. It is not AP2's Merchant
Payment Processor role.

Funds:
- SPT: merchant's existing Stripe balance. ACN does not hold the money
  and does not open a new ACN balance.
- Tempo hash: chain node is the authority. ACN does not hold coins.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import structlog

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    normalize_amount,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_service import LedgerService
from acn.services.on_chain_receipt import (
    OnChainNodeAuthority,
    OnChainUnconfirmed,
    channel_receipt_from_on_chain,
)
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
    StripeReceiptAuthority,
    StripeReceiptRejected,
    StripeRequiresAction,
    channel_receipt_from_stripe,
)

from .handshake import (
    MachinePaymentChallenge,
    MachinePaymentCredential,
    MachinePaymentRejected,
    challenge_is_expired,
    parse_http_402_challenge,
    parse_payment_credential,
)

logger = structlog.get_logger(__name__)

PROTOCOL_DISPLAY_NAME = "Machine Payments Protocol"
AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE = (
    "AP2 Merchant Payment Processor is a processor role in AP2 text. "
    "It is not this Machine Payments Protocol module."
)

SettlementVerdict = Literal["accepted", "pending", "failed", "parsed"]


@dataclass(frozen=True, slots=True)
class MachinePaymentSettlement:
    """Wallet-layer outcome after handshake parse and authority check."""

    verdict: SettlementVerdict
    challenge: MachinePaymentChallenge
    credential: MachinePaymentCredential | None
    payment_task: PaymentTask | None
    ledger_entry: LedgerEntry | None
    channel: LedgerChannel | None
    settlement_destination: str
    reason: str


class MachinePaymentsProtocol:
    """HTTP 402 Machine Payments Protocol sitting beside AP2.

    Parsing lives here. Acceptance reuses Stripe receipt and on-chain
    confirmation. Success is the existing park + backfill path.
    """

    def __init__(
        self,
        *,
        ledger: LedgerService,
        payment_tasks: PaymentTaskManager,
        stripe_authority: StripeReceiptAuthority | None = None,
        on_chain_authority: OnChainNodeAuthority | None = None,
    ) -> None:
        self._ledger = ledger
        self._payment_tasks = payment_tasks
        self._stripe_authority = stripe_authority
        self._on_chain_authority = on_chain_authority

    def parse_challenge(
        self,
        *,
        status_code: int,
        headers: Mapping[str, str | Sequence[str]],
    ) -> tuple[MachinePaymentChallenge, ...]:
        """Parse a merchant 402. The parse itself is not payment success."""
        return parse_http_402_challenge(status_code=status_code, headers=headers)

    async def settle(
        self,
        *,
        status_code: int,
        challenge_headers: Mapping[str, str | Sequence[str]],
        credential_headers: Mapping[str, str | Sequence[str]],
        payment_task_id: str,
        idempotency_key: str | None = None,
        claimed_success: bool | None = None,
        now: datetime | None = None,
    ) -> MachinePaymentSettlement:
        """Parse the handshake, then accept only through the wallet layer.

        ``claimed_success`` is ignored. A payload cannot override the
        Stripe or chain authority.
        """
        del claimed_success
        moment = now or datetime.now(UTC)
        challenges = self.parse_challenge(
            status_code=status_code,
            headers=challenge_headers,
        )
        credential = parse_payment_credential(
            headers=credential_headers,
            challenges=challenges,
        )
        challenge = next(
            item for item in challenges if item.challenge_id == credential.challenge_id
        )
        if not (challenge.expires or "").strip():
            raise MachinePaymentRejected("missing_expires")
        if challenge_is_expired(challenge, now=moment):
            raise MachinePaymentRejected("challenge_expired")
        echoed_expires = str(credential.echoed_challenge.get("expires") or "").strip()
        if not echoed_expires:
            raise MachinePaymentRejected("missing_expires")
        echoed_challenge = MachinePaymentChallenge(
            challenge_id=challenge.challenge_id,
            realm=challenge.realm,
            method=challenge.method,
            intent=challenge.intent,
            request_b64=challenge.request_b64,
            request=challenge.request,
            expires=echoed_expires,
        )
        if challenge_is_expired(echoed_challenge, now=moment):
            raise MachinePaymentRejected("challenge_expired")
        key = (idempotency_key or challenge.challenge_id).strip()
        if not key:
            raise MachinePaymentRejected("missing_idempotency_key")

        task = await self._require_task(payment_task_id)
        stored = await self._ledger.get_entry(key)
        if stored is not None and stored.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise MachinePaymentRejected("idempotency_key_conflict")
            if stored.direction is LedgerDirection.CREDIT:
                raise MachinePaymentRejected("refund_entry_is_not_payment")
            if stored.channel not in {LedgerChannel.STRIPE, LedgerChannel.ON_CHAIN}:
                raise MachinePaymentRejected("refund_entry_is_not_payment")
            return MachinePaymentSettlement(
                verdict=(
                    "accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "failed"
                ),
                challenge=challenge,
                credential=credential,
                payment_task=task,
                ledger_entry=stored,
                channel=stored.channel,
                settlement_destination=(
                    "merchant_stripe_balance"
                    if challenge.method == "stripe"
                    else "chain"
                ),
                reason=(
                    "authority_accepted"
                    if stored.status is LedgerEntryStatus.SUCCEEDED
                    else "authority_failed"
                ),
            )
        try:
            await refuse_if_already_paid(self._ledger, task, idempotency_key=key)
        except (PaymentAlreadyCharged, PaymentNotChargeable) as exc:
            raise MachinePaymentRejected(str(exc)) from exc
        fresh = await self._require_task(payment_task_id)
        stored_challenge = str(
            (fresh.task_metadata or {}).get("challenge_id") or ""
        ).strip()
        if stored_challenge and stored_challenge != challenge.challenge_id:
            await self._note_rejected_identity(
                payment_task_id,
                "rejected_challenge_id",
                challenge.challenge_id,
            )
            raise MachinePaymentRejected("challenge_mismatch")

        if credential.method == "stripe":
            return await self._settle_spt(
                challenge=challenge,
                credential=credential,
                payment_task_id=payment_task_id,
                idempotency_key=key,
                now=moment,
            )
        if credential.method == "tempo":
            return await self._settle_stablecoin(
                challenge=challenge,
                credential=credential,
                payment_task_id=payment_task_id,
                idempotency_key=key,
                now=moment,
            )
        raise MachinePaymentRejected("no_usable_credential")

    async def _settle_spt(
        self,
        *,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential,
        payment_task_id: str,
        idempotency_key: str,
        now: datetime,
    ) -> MachinePaymentSettlement:
        if self._stripe_authority is None:
            raise MachinePaymentRejected("stripe_authority_required")
        token = (credential.shared_payment_token or "").strip()
        if not token:
            raise MachinePaymentRejected("missing_spt")
        amount, currency = _stripe_amount_and_currency(challenge.request)
        task = await self._require_task(payment_task_id)
        try:
            bind_to_payment_task(
                task,
                amount=amount,
                currency=currency,
                channel="stripe",
                order_id=challenge.challenge_id,
            )
        except OrderBindingRejected as exc:
            raise MachinePaymentRejected(str(exc)) from exc
        amount, currency = task.amount, task.currency
        replay = await self._begin_charge(
            payment_task_id=payment_task_id,
            idempotency_key=idempotency_key,
            challenge=challenge,
            credential=credential,
        )
        if replay is not None:
            return replay
        try:
            charged = await self._stripe_authority.charge_off_session(
                amount=amount,
                currency=currency,
                idempotency_key=idempotency_key,
                shared_payment_token=token,
            )
        except StripeReceiptRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise MachinePaymentRejected(str(exc) or "stripe_charge_rejected") from exc
        try:
            bind_authority_receipt(
                task,
                amount=charged.amount,
                currency=charged.currency,
                channel="stripe",
            )
        except OrderBindingRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise MachinePaymentRejected(str(exc)) from exc
        receipt = channel_receipt_from_stripe(
            idempotency_key=idempotency_key,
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
            account_identifier=receipt.account_identifier,
            channel_event_id=receipt.channel_event_id,
        )
        # Payload success bits are discarded by LedgerService.
        receipt = _force_payload_claim(receipt, claimed=True)
        try:
            return await self._park_and_backfill(
                challenge=challenge,
                credential=credential,
                receipt=receipt,
                payment_task_id=payment_task_id,
                destination="merchant_stripe_balance",
                payment_ref=charged.payment_intent_id or charged.charge_id,
                now=now,
            )
        except LedgerChannelEventConflict as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise MachinePaymentRejected(str(exc)) from exc

    async def _settle_stablecoin(
        self,
        *,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential,
        payment_task_id: str,
        idempotency_key: str,
        now: datetime,
    ) -> MachinePaymentSettlement:
        if self._on_chain_authority is None:
            raise MachinePaymentRejected("on_chain_authority_required")
        tx_hash = (credential.tx_hash or "").strip()
        if not tx_hash:
            raise MachinePaymentRejected("missing_stablecoin_proof")
        amount, asset, recipient = _tempo_transfer(challenge.request)
        network = _tempo_network(challenge.request)
        task = await self._require_task(payment_task_id)
        try:
            bind_to_payment_task(
                task,
                amount=amount,
                currency=asset,
                channel="on_chain",
                network=network,
                recipient=recipient,
                order_id=challenge.challenge_id,
            )
        except OrderBindingRejected as exc:
            raise MachinePaymentRejected(str(exc)) from exc
        amount, asset = task.amount, task.currency
        replay = await self._begin_charge(
            payment_task_id=payment_task_id,
            idempotency_key=idempotency_key,
            challenge=challenge,
            credential=credential,
        )
        if replay is not None:
            return replay
        node_receipt = await self._on_chain_authority.retrieve_receipt(tx_hash)
        if node_receipt is None:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise MachinePaymentRejected("missing_on_chain_receipt")
        try:
            bind_authority_receipt(
                task,
                amount=node_receipt.amount,
                currency=node_receipt.asset,
                channel="on_chain",
                network=node_receipt.network,
                recipient=node_receipt.recipient,
            )
        except OrderBindingRejected as exc:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise MachinePaymentRejected(str(exc)) from exc
        receipt = channel_receipt_from_on_chain(
            idempotency_key=idempotency_key,
            on_chain_receipt=node_receipt,
            direction=LedgerDirection.DEBIT,
            payment_task_id=payment_task_id,
        )
        # Expected transfer comes from the challenge, not the payload bit.
        receipt = ChannelReceipt(
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=receipt.direction,
            amount=task.amount,
            channel_succeeded=True,
            payment_task_id=payment_task_id,
            billing_transaction_id=tx_hash,
            channel_target_ref=recipient,
            amount_unit=task.currency.strip().lower(),
            network=getattr(node_receipt, "network", None),
            transfer_index=getattr(node_receipt, "transfer_index", None),
        )
        return await self._park_and_backfill(
            challenge=challenge,
            credential=credential,
            receipt=receipt,
            payment_task_id=payment_task_id,
            destination="chain",
            payment_ref=tx_hash,
            now=now,
        )

    async def _park_and_backfill(
        self,
        *,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential,
        receipt: ChannelReceipt,
        payment_task_id: str,
        destination: str,
        payment_ref: str | None,
        now: datetime,
    ) -> MachinePaymentSettlement:
        try:
            parked = await self._ledger.note_receipt_arrived(receipt, now=now)
        except StripeRequiresAction:
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_PENDING,
                challenge=challenge,
                credential=credential,
                verdict="pending",
                payment_ref=payment_ref,
            )
            logger.info(
                "machine_payments_spt_requires_action",
                payment_task_id=payment_task_id,
                challenge_id=challenge.challenge_id,
            )
            return MachinePaymentSettlement(
                verdict="pending",
                challenge=challenge,
                credential=credential,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.STRIPE,
                settlement_destination=destination,
                reason="requires_action",
            )
        except OnChainUnconfirmed:
            task = await self._attach_event(
                await self._require_task(payment_task_id),
                status=PaymentTaskStatus.PAYMENT_PENDING,
                challenge=challenge,
                credential=credential,
                verdict="pending",
                payment_ref=payment_ref,
            )
            logger.info(
                "machine_payments_on_chain_unconfirmed",
                payment_task_id=payment_task_id,
                challenge_id=challenge.challenge_id,
            )
            return MachinePaymentSettlement(
                verdict="pending",
                challenge=challenge,
                credential=credential,
                payment_task=task,
                ledger_entry=None,
                channel=LedgerChannel.ON_CHAIN,
                settlement_destination=destination,
                reason="unconfirmed",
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
            challenge=challenge,
            credential=credential,
            verdict=verdict,
            payment_ref=payment_ref,
        )
        logger.info(
            "machine_payments_settled",
            payment_task_id=payment_task_id,
            challenge_id=challenge.challenge_id,
            verdict=verdict,
            ledger_status=filled.status.value,
            parked_status=parked.status.value,
            destination=destination,
        )
        return MachinePaymentSettlement(
            verdict=verdict,
            challenge=challenge,
            credential=credential,
            payment_task=task,
            ledger_entry=filled,
            channel=receipt.channel,
            settlement_destination=destination,
            reason=reason,
        )

    async def _note_rejected_identity(
        self,
        payment_task_id: str,
        field: str,
        value: str,
    ) -> None:
        task = await self._require_task(payment_task_id)
        task.task_metadata = {**task.task_metadata, field: value}
        await self._payment_tasks._save_task(task)

    async def _begin_charge(
        self,
        *,
        payment_task_id: str,
        idempotency_key: str,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential,
    ) -> MachinePaymentSettlement | None:
        """Bind identity, then occupy. Write pending only after the hold.

        A same-key caller that did not create the hold reads the first
        result and does not charge. A status that is no longer chargeable
        drops this hold before any channel call.
        """
        try:
            await bind_charge_identity(
                self._payment_tasks.redis,
                payment_task_id,
                idempotency_key,
                challenge.challenge_id,
            )
            acquired = await occupy_payment_charge(
                self._payment_tasks.redis,
                payment_task_id,
                idempotency_key,
            )
        except PaymentIdentityConflict as exc:
            raise MachinePaymentRejected(str(exc)) from exc
        except PaymentChargeOccupied as exc:
            raise MachinePaymentRejected(str(exc)) from exc
        if not acquired:
            return await self._inflight_settlement(
                challenge=challenge,
                credential=credential,
                payment_task_id=payment_task_id,
                idempotency_key=idempotency_key,
            )
        try:
            fresh = await self._require_task(payment_task_id)
            try:
                await refuse_if_already_paid(
                    self._ledger, fresh, idempotency_key=idempotency_key
                )
            except (PaymentAlreadyCharged, PaymentNotChargeable) as exc:
                raise MachinePaymentRejected(str(exc)) from exc
            await self._attach_event(
                fresh,
                status=PaymentTaskStatus.PAYMENT_PENDING,
                challenge=challenge,
                credential=credential,
                verdict="parsed",
            )
        except MachinePaymentRejected:
            await release_payment_charge(
                self._payment_tasks.redis, payment_task_id, idempotency_key
            )
            raise
        return None

    async def _inflight_settlement(
        self,
        *,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential,
        payment_task_id: str,
        idempotency_key: str,
    ) -> MachinePaymentSettlement:
        stored = await self._ledger.get_entry(idempotency_key)
        task = await self._require_task(payment_task_id)
        destination = (
            "merchant_stripe_balance" if challenge.method == "stripe" else "chain"
        )
        channel = (
            LedgerChannel.STRIPE
            if challenge.method == "stripe"
            else LedgerChannel.ON_CHAIN
        )
        if stored is not None and stored.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            if stored.payment_task_id and stored.payment_task_id != payment_task_id:
                raise MachinePaymentRejected("idempotency_key_conflict")
            succeeded = stored.status is LedgerEntryStatus.SUCCEEDED
            return MachinePaymentSettlement(
                verdict="accepted" if succeeded else "failed",
                challenge=challenge,
                credential=credential,
                payment_task=task,
                ledger_entry=stored,
                channel=stored.channel,
                settlement_destination=destination,
                reason="authority_accepted" if succeeded else "authority_failed",
            )
        return MachinePaymentSettlement(
            verdict="pending",
            challenge=challenge,
            credential=credential,
            payment_task=task,
            ledger_entry=None,
            channel=channel,
            settlement_destination=destination,
            reason="payment_charge_in_progress",
        )

    async def _require_task(self, payment_task_id: str) -> PaymentTask:
        task = await self._payment_tasks.get_task(payment_task_id)
        if task is None:
            raise MachinePaymentRejected("payment_task_not_found")
        return task

    async def _attach_event(
        self,
        task: PaymentTask,
        *,
        status: PaymentTaskStatus,
        challenge: MachinePaymentChallenge,
        credential: MachinePaymentCredential | None,
        verdict: str,
        payment_ref: str | None = None,
    ) -> PaymentTask:
        metadata = {
            "protocol": PROTOCOL_DISPLAY_NAME,
            "protocol_module": "acn.protocols.machine_payments",
            "ap2_role_distinction": AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE,
            "challenge_id": challenge.challenge_id,
            "method": challenge.method,
            "intent": challenge.intent,
            "handshake_verdict": verdict,
            "settlement_destination": (
                "merchant_stripe_balance" if challenge.method == "stripe" else "chain"
            ),
        }
        if credential is not None:
            metadata["credential_method"] = credential.method
        updated = await self._payment_tasks.update_task_status(
            task.task_id,
            status,
            tx_hash=payment_ref if challenge.method == "tempo" else None,
            metadata=metadata,
        )
        stored = await self._payment_tasks.get_task(updated.task_id)
        if stored is None:
            raise MachinePaymentRejected("payment_task_not_found")
        stored.task_metadata = merge_task_metadata(stored.task_metadata, metadata)
        if payment_ref and challenge.method == "stripe":
            stored.payment_id = payment_ref
        # PaymentTaskManager.update_task_status reloads the row, so the
        # protocol metadata is written through the same Redis task body.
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


def _stripe_amount_and_currency(request: Mapping[str, Any]) -> tuple[str, str]:
    currency = str(request.get("currency") or "").strip().lower()
    if not currency:
        raise MachinePaymentRejected("missing_currency")
    return _ledger_amount(request, require_decimals=True), currency


def _tempo_transfer(request: Mapping[str, Any]) -> tuple[str, str, str]:
    asset = str(request.get("currency") or "").strip()
    recipient = str(request.get("recipient") or "").strip()
    if not asset:
        raise MachinePaymentRejected("missing_currency")
    if not recipient:
        raise MachinePaymentRejected("missing_recipient")
    return _ledger_amount(request, require_decimals=False), asset, recipient


def _tempo_network(request: Mapping[str, Any]) -> str | None:
    raw = request.get("network") or request.get("networkId")
    if raw is None:
        details = request.get("methodDetails")
        if isinstance(details, Mapping):
            raw = details.get("network") or details.get("networkId")
    text = str(raw or "").strip()
    return text or None


def _ledger_amount(request: Mapping[str, Any], *, require_decimals: bool) -> str:
    raw = str(request.get("amount") or "").strip()
    if not raw:
        raise MachinePaymentRejected("missing_amount")
    decimals = request.get("decimals")
    if require_decimals and decimals is None and "." not in raw:
        raise MachinePaymentRejected("missing_decimals")
    if decimals is None or "." in raw:
        return normalize_amount(raw)
    try:
        places = int(decimals)
        scaled = Decimal(raw) / (Decimal(10) ** places)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise MachinePaymentRejected("amount_unreadable") from exc
    return normalize_amount(format(scaled, "f"))
