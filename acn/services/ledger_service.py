"""Ledger writes that sit beside settlement, and the receipt clocks.

The settlement occurrence is inserted by ``task_service`` inside the
Unit-of-Work session. This service owns the two later clocks:

- park a receipt that arrived before the row was backfilled
  (Decision 11). Parking does not mark the row succeeded.
- backfill that row from the receipt.
- fail ``awaiting_receipt`` rows once a caller-supplied deadline has
  passed, and leave ``receipt_unfilled`` rows alone (Decision 13).

No scheduler is started here. The deadline is an argument. ADR-0017
does not choose a duration, and this module does not invent one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog

from ..core.entities.ledger_entry import (
    EXTERNAL_CHANNELS,
    ChannelReceipt,
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    LedgerInvariantError,
    LedgerNotBackfillable,
    channel_event_id_for,
    ensure_insertable,
    normalize_amount,
    receipt_payload_is_empty,
    recovery_intent_for,
)
from ..core.interfaces.ledger_repository import ILedgerRepository
from ..core.interfaces.settlement_outbox_repository import SettlementEvent
from .alipay_receipt import (
    AlipayChannelPort,
    AlipayReceiptRejected,
    AlipayReceiptUnchecked,
    AlipayRequiresConfirmation,
    validate_alipay_receipt,
)
from .alipay_receipt import (
    expected_charge_from_receipt as expected_alipay_charge_from_receipt,
)
from .alipay_receipt import (
    receipt_with_authority_outcome as alipay_receipt_with_authority_outcome,
)
from .google_pay_receipt import (
    GooglePayChannelPort,
    GooglePayReceiptRejected,
    GooglePayReceiptUnchecked,
    GooglePayRequiresConfirmation,
    validate_google_pay_receipt,
)
from .google_pay_receipt import (
    expected_charge_from_receipt as expected_google_pay_charge_from_receipt,
)
from .google_pay_receipt import (
    receipt_with_authority_outcome as google_pay_receipt_with_authority_outcome,
)
from .on_chain_receipt import (
    OnChainNodeAuthority,
    OnChainReceiptRejected,
    OnChainReceiptUnchecked,
    OnChainUnconfirmed,
    expected_transfer_from_receipt,
    validate_on_chain_receipt,
)
from .on_chain_receipt import (
    receipt_with_authority_outcome as on_chain_receipt_with_authority_outcome,
)
from .stripe_receipt import (
    StripeReceiptAuthority,
    StripeReceiptRejected,
    StripeReceiptUnchecked,
    StripeRequiresAction,
    expected_charge_from_receipt,
    receipt_with_authority_outcome,
    validate_stripe_receipt,
)

logger = structlog.get_logger(__name__)

_PLATFORM_CREDIT_CURRENCIES = frozenset({"credits", "ap_points"})
_ON_CHAIN_CURRENCIES = frozenset({"eth", "usdc"})


class LedgerExpiryUnconfigured(RuntimeError):
    """``ledger_pending_max_age_sec`` is unset. The ADR does not supply a duration."""


def channel_for_reward_currency(currency: str) -> LedgerChannel | None:
    """Map a task reward currency onto a ledger channel.

    Stripe and PayPal are not inferred from a currency code. Callers
    that already know the rail pass ``LedgerChannel`` on the receipt.
    """
    normalized = currency.strip().lower()
    if normalized in _PLATFORM_CREDIT_CURRENCIES:
        return LedgerChannel.BACKEND_CREDITS
    if normalized in _ON_CHAIN_CURRENCIES:
        return LedgerChannel.ON_CHAIN
    return None


def deadline_for_max_age(*, now: datetime, max_age_sec: float | None) -> datetime:
    """Turn the configured max age into a deadline.

    ``None`` is refused. There is no stand-in duration.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if max_age_sec is None:
        raise LedgerExpiryUnconfigured(
            "ledger_pending_max_age_sec is unset; ADR-0017 does not define a duration"
        )
    if max_age_sec <= 0:
        raise ValueError("ledger_pending_max_age_sec must be positive")
    return now - timedelta(seconds=max_age_sec)


def entry_for_settlement_event(event: SettlementEvent) -> LedgerEntry | None:
    """Build the ledger row that shares the settlement outbox idempotency key.

    Status is ``awaiting_receipt``. The channel has not reported yet, so
    the row is not succeeded. Returns None when the reward is not a
    positive occurrence on a channel this writer can name.
    """
    payload = event.payload
    currency = str(payload.get("reward_currency") or "")
    channel = channel_for_reward_currency(currency)
    if channel is None:
        logger.info(
            "ledger_entry_skipped_unknown_channel",
            event_id=event.event_id,
            reward_currency=currency,
        )
        return None
    raw_amount = str(payload.get("reward") or "0")
    try:
        amount = normalize_amount(raw_amount)
    except ValueError:
        logger.info(
            "ledger_entry_skipped_bad_amount",
            event_id=event.event_id,
            reward=raw_amount,
        )
        return None
    if Decimal(amount) <= 0:
        return None
    payment_raw = payload.get("payment_task_id")
    payment_task_id = str(payment_raw) if payment_raw else None
    account_raw = payload.get("account_identifier") or payload.get("creator_id")
    account_identifier = str(account_raw).strip() if account_raw else None
    entry = LedgerEntry(
        idempotency_key=event.event_id,
        channel=channel,
        direction=LedgerDirection.CREDIT,
        amount=amount,
        amount_unit=currency.strip().lower() or None,
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        custody_account_id=None,
        payment_task_id=payment_task_id,
        billing_transaction_id=None,
        task_id=event.task_id,
        account_identifier=account_identifier or None,
    )
    ensure_insertable(entry)
    if len(entry.amount) > 64:
        return None
    return entry


def _same_order_retry(booked: LedgerEntry, receipt: ChannelReceipt) -> bool:
    """True when this receipt repeats the order that already owns the event."""
    booked_task = (booked.payment_task_id or "").strip()
    receipt_task = (receipt.payment_task_id or "").strip()
    if not booked_task or booked_task != receipt_task:
        return False
    if booked.direction is not LedgerDirection(receipt.direction):
        return False
    if booked.channel is not LedgerChannel(receipt.channel):
        return False
    if booked.amount != normalize_amount(receipt.amount):
        return False
    booked_unit = (booked.amount_unit or "").strip().lower()
    receipt_unit = (receipt.amount_unit or "").strip().lower()
    if booked_unit and receipt_unit and booked_unit != receipt_unit:
        return False
    return True


class LedgerService:
    """Park, backfill, and expire ledger entries.

    Stripe receipts are checked against :class:`StripeReceiptAuthority`
    before they can park or backfill. On-chain receipts are checked
    against :class:`OnChainNodeAuthority` the same way. Alipay receipts
    are checked against :class:`AlipayChannelPort`. Google Pay receipts
    are checked against :class:`GooglePayChannelPort`. A payload arriving
    is not success. PayPal and backend credits keep the existing clocks.
    """

    def __init__(
        self,
        repository: ILedgerRepository,
        *,
        stripe_authority: StripeReceiptAuthority | None = None,
        on_chain_authority: OnChainNodeAuthority | None = None,
        alipay_authority: AlipayChannelPort | None = None,
        google_pay_authority: GooglePayChannelPort | None = None,
    ) -> None:
        self._repository = repository
        self._stripe_authority = stripe_authority
        self._on_chain_authority = on_chain_authority
        self._alipay_authority = alipay_authority
        self._google_pay_authority = google_pay_authority

    async def note_receipt_arrived(
        self,
        receipt: ChannelReceipt,
        *,
        now: datetime | None = None,
        session: Any | None = None,
    ) -> LedgerEntry:
        """Insert ``receipt_unfilled`` when the receipt beat the entry.

        Insert happens first. A duplicate idempotency key does not add a
        second row and does not flip an existing row to succeeded.
        ``session`` is typed loosely because the Unit of Work token is
        opaque; the PostgreSQL repository narrows it.
        """
        moment = now or datetime.now(UTC)
        receipt = await self._checked_channel_receipt(receipt, parking=True)
        replay = await self._reject_consumed_channel_event(receipt, session=session)
        if replay is not None:
            logger.info(
                "ledger_channel_event_replay",
                idempotency_key=receipt.idempotency_key,
                booked_key=replay.idempotency_key,
            )
            return replay
        parked = LedgerEntry(
            account_identifier=receipt.account_identifier,
            channel_event_id=channel_event_id_for(receipt),
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=receipt.direction,
            amount=receipt.amount,
            amount_unit=receipt.amount_unit,
            status=LedgerEntryStatus.RECEIPT_UNFILLED,
            custody_account_id=receipt.custody_account_id,
            payment_task_id=receipt.payment_task_id,
            billing_transaction_id=receipt.billing_transaction_id,
            task_id=receipt.task_id,
            channel_target_ref=receipt.channel_target_ref,
            receipt_payload=receipt.to_payload(),
            created_at=moment,
            updated_at=moment,
        )
        if parked.status is not LedgerEntryStatus.RECEIPT_UNFILLED:
            raise LedgerInvariantError("receipt arrival must not insert a succeeded entry")
        inserted = await self._repository.insert(parked, session=session)
        stored = await self._repository.get_by_idempotency_key(
            receipt.idempotency_key,
            session=session,
        )
        if stored is None:
            raise LedgerInvariantError("ledger insert did not leave a row")
        stored.assert_receipt_matches_row(receipt)
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            logger.info(
                "ledger_receipt_left_existing_success",
                idempotency_key=receipt.idempotency_key,
            )
            return stored
        if inserted:
            if stored.status is not LedgerEntryStatus.RECEIPT_UNFILLED:
                raise LedgerInvariantError("receipt arrival inserted a non-pending row")
            logger.info(
                "ledger_receipt_parked",
                idempotency_key=receipt.idempotency_key,
                channel=stored.channel.value,
                status=stored.status.value,
            )
            return stored
        if stored.status is LedgerEntryStatus.AWAITING_RECEIPT:
            prior = stored.status.value
            stored.park_receipt(receipt, now=moment)
            if stored.status is not LedgerEntryStatus.RECEIPT_UNFILLED:
                raise LedgerInvariantError("parking a receipt must not mark success")
            await self._repository.save(
                stored, session=session, expected_status=prior
            )
            logger.info(
                "ledger_receipt_parked_existing",
                idempotency_key=receipt.idempotency_key,
                status=stored.status.value,
            )
            return stored
        if stored.status is LedgerEntryStatus.SUSPENDED:
            prior = stored.status.value
            stored.park_receipt(receipt, now=moment)
            if stored.status is not LedgerEntryStatus.SUSPENDED:
                raise LedgerInvariantError("a receipt during a hang must not clear the suspension")
            await self._repository.save(
                stored, session=session, expected_status=prior
            )
            logger.info(
                "ledger_receipt_held_while_suspended",
                idempotency_key=receipt.idempotency_key,
                status=stored.status.value,
            )
            return stored
        logger.info(
            "ledger_receipt_duplicate",
            idempotency_key=receipt.idempotency_key,
            status=stored.status.value,
        )
        return stored

    async def backfill_from_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        now: datetime | None = None,
        session: Any | None = None,
    ) -> LedgerEntry:
        """Fill the parked entry from the receipt and apply its outcome.

        ``channel_succeeded`` true becomes ``succeeded``. False becomes
        ``failed`` with no clawback intent. A missing row is not created
        here; park it first.
        """
        moment = now or datetime.now(UTC)
        receipt = await self._checked_channel_receipt(receipt, parking=False)
        replay = await self._reject_consumed_channel_event(receipt, session=session)
        if replay is not None:
            if replay.status in (
                LedgerEntryStatus.SUCCEEDED,
                LedgerEntryStatus.FAILED,
            ):
                return replay
            receipt = replace(receipt, idempotency_key=replay.idempotency_key)
        stored = await self._repository.get_by_idempotency_key(
            receipt.idempotency_key,
            session=session,
        )
        if stored is None:
            raise LedgerEntryNotFound(receipt.idempotency_key)
        stored.assert_receipt_matches_row(receipt)
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            return stored
        prior = stored.status.value
        stored.apply_backfill(receipt, now=moment)
        await self._repository.save(
            stored, session=session, expected_status=prior
        )
        logger.info(
            "ledger_backfilled",
            idempotency_key=stored.idempotency_key,
            status=stored.status.value,
            channel=stored.channel.value,
        )
        return stored

    async def book_within_order_cap(
        self,
        receipt: ChannelReceipt,
        *,
        order_amount: str,
        now: datetime | None = None,
        session: Any | None = None,
    ) -> LedgerEntry:
        """Park and backfill one receipt without exceeding the order.

        The repository holds the order lock across the read and the
        write. A channel success that does not fit is suspended with
        the receipt kept for manual review.
        """
        moment = now or datetime.now(UTC)
        receipt = await self._checked_channel_receipt(receipt, parking=False)
        await self._reject_consumed_channel_event(receipt, session=session)
        proposal = LedgerEntry(
            account_identifier=receipt.account_identifier,
            channel_event_id=channel_event_id_for(receipt),
            idempotency_key=receipt.idempotency_key,
            channel=receipt.channel,
            direction=receipt.direction,
            amount=receipt.amount,
            amount_unit=receipt.amount_unit,
            status=LedgerEntryStatus.RECEIPT_UNFILLED,
            custody_account_id=receipt.custody_account_id,
            payment_task_id=receipt.payment_task_id,
            billing_transaction_id=receipt.billing_transaction_id,
            task_id=receipt.task_id,
            channel_target_ref=receipt.channel_target_ref,
            receipt_payload=receipt.to_payload(),
            created_at=moment,
            updated_at=moment,
        )
        if proposal.status is not LedgerEntryStatus.RECEIPT_UNFILLED:
            raise LedgerInvariantError("order cap booking must start unfilled")
        booked = await self._repository.book_capped_receipt(
            proposal,
            order_amount=order_amount,
            channel_succeeded=receipt.channel_succeeded,
            now=moment,
            session=session,
        )
        logger.info(
            "ledger_order_cap_booked",
            idempotency_key=booked.idempotency_key,
            status=booked.status.value,
            direction=booked.direction.value,
            payment_task_id=booked.payment_task_id,
        )
        return booked

    async def expire_pending(
        self,
        *,
        now: datetime,
        deadline: datetime,
        session: Any | None = None,
    ) -> list[LedgerEntry]:
        """Fail receipt-not-arrived rows created at or before ``deadline``.

        ``deadline`` is required. Rows in ``receipt_unfilled`` are logged
        and left pending even when they are older than ``deadline``.
        ``suspended`` rows are skipped. An ``awaiting_receipt`` row that
        already holds ``receipt_payload`` is skipped too: the hang write
        may have been rejected, and the receipt must still be backfilled
        rather than timed out to failure. The recovery intent is data.
        This method does not call a channel.
        """
        if now.tzinfo is None or deadline.tzinfo is None:
            raise ValueError("now and deadline must be timezone-aware")
        if deadline > now:
            raise ValueError("deadline must not be after now")
        due = await self._repository.list_pending_due(
            deadline=deadline,
            session=session,
        )
        failed: list[LedgerEntry] = []
        for row in due:
            if row.created_at is None or row.created_at > deadline:
                continue
            if row.status is LedgerEntryStatus.SUSPENDED:
                logger.info(
                    "ledger_suspended_not_expired",
                    idempotency_key=row.idempotency_key,
                    channel=row.channel.value,
                )
                continue
            if row.status is LedgerEntryStatus.RECEIPT_UNFILLED:
                logger.info(
                    "ledger_receipt_unfilled_not_expired",
                    idempotency_key=row.idempotency_key,
                    channel=row.channel.value,
                    created_at=row.created_at.isoformat(),
                )
                continue
            if row.status is not LedgerEntryStatus.AWAITING_RECEIPT:
                continue
            if not receipt_payload_is_empty(row.receipt_payload):
                logger.info(
                    "ledger_awaiting_receipt_with_payload_not_expired",
                    idempotency_key=row.idempotency_key,
                    channel=row.channel.value,
                )
                continue
            intent = recovery_intent_for(row)
            if row.channel in EXTERNAL_CHANNELS and intent.returns_to_custody:
                raise LedgerInvariantError(
                    "external channel timeout must not return to the custody account"
                )
            changed = await self._repository.fail_if_awaiting_receipt(
                idempotency_key=row.idempotency_key,
                recovery_intent=intent,
                failed_at=now,
                session=session,
            )
            if not changed:
                continue
            row.status = LedgerEntryStatus.FAILED
            row.recovery_intent = intent
            row.failed_at = now
            row.updated_at = now
            failed.append(row)
            logger.info(
                "ledger_awaiting_receipt_expired",
                idempotency_key=row.idempotency_key,
                channel=row.channel.value,
                recovery_target=intent.target.value,
                returns_to_custody=intent.returns_to_custody,
            )
        return failed

    async def get_entry(
        self,
        idempotency_key: str,
        *,
        session: Any | None = None,
    ) -> LedgerEntry | None:
        """Return the stored row for this key, or None."""
        return await self._repository.get_by_idempotency_key(
            idempotency_key, session=session
        )

    async def get_by_channel_event_id(
        self,
        channel_event_id: str,
        *,
        session: Any | None = None,
    ) -> LedgerEntry | None:
        """Return the row that already consumed this channel event, if any."""
        return await self._repository.get_by_channel_event_id(
            channel_event_id, session=session
        )

    async def list_by_payment_task_id(
        self,
        payment_task_id: str,
        *,
        session: Any | None = None,
    ) -> list[LedgerEntry]:
        """Return ledger rows booked to one payment task."""
        return await self._repository.list_by_payment_task_id(
            payment_task_id, session=session
        )

    async def book_settlement_success(
        self,
        *,
        idempotency_key: str,
        now: datetime | None = None,
        session: Any | None = None,
        receipt_id: str | None = None,
    ) -> LedgerEntry | None:
        """Mark the settlement row succeeded after the channel reported success.

        Uses the settlement outbox event id as the idempotency key.
        ``receipt_id`` is the channel receipt from the release. It is
        stored as the billing transaction and the channel target so a
        later reconciliation can match that receipt. A missing row is
        left missing: a path with no money movement must not create an
        awaiting-receipt row here. Retry of an already succeeded key
        returns the stored success.
        """
        moment = now or datetime.now(UTC)
        identity = (receipt_id or "").strip() or None
        stored = await self._repository.get_by_idempotency_key(
            idempotency_key,
            session=session,
        )
        if stored is None:
            return None
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            return stored
        if stored.status is LedgerEntryStatus.SUSPENDED:
            raise LedgerNotBackfillable(
                "cannot succeed a suspended ledger entry without an explicit release"
            )
        receipt = ChannelReceipt(
            idempotency_key=stored.idempotency_key,
            channel=stored.channel,
            direction=stored.direction,
            amount=stored.amount,
            channel_succeeded=True,
            custody_account_id=stored.custody_account_id,
            payment_task_id=stored.payment_task_id,
            billing_transaction_id=identity or stored.billing_transaction_id,
            task_id=stored.task_id,
            channel_target_ref=identity or stored.channel_target_ref,
            amount_unit=stored.amount_unit,
            account_identifier=stored.account_identifier,
            channel_event_id=stored.channel_event_id,
        )
        prior = stored.status.value
        if stored.status is LedgerEntryStatus.AWAITING_RECEIPT:
            stored.park_receipt(receipt, now=moment)
            await self._repository.save(
                stored, session=session, expected_status=prior
            )
            prior = stored.status.value
        stored.apply_backfill(receipt, now=moment)
        await self._repository.save(
            stored, session=session, expected_status=prior
        )
        logger.info(
            "ledger_settlement_booked_success",
            idempotency_key=stored.idempotency_key,
            status=stored.status.value,
            task_id=stored.task_id,
        )
        return stored

    async def _reject_consumed_channel_event(
        self,
        receipt: ChannelReceipt,
        *,
        session: Any | None = None,
    ) -> LedgerEntry | None:
        """Reject a channel event that already belongs to another order.

        The same idempotency key stays on that key's own path. A repeat
        of the order that already owns the event returns that row.
        """
        event_id = channel_event_id_for(receipt)
        if event_id is None:
            return None
        booked = await self._repository.get_by_channel_event_id(
            event_id, session=session
        )
        if booked is None or booked.idempotency_key == receipt.idempotency_key:
            return None
        if _same_order_retry(booked, receipt):
            return booked
        raise LedgerChannelEventConflict(
            "channel event already booked to another order"
        )

    async def _checked_channel_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        parking: bool,
    ) -> ChannelReceipt:
        """Replace a channel payload with the authority outcome."""
        if receipt.channel is LedgerChannel.STRIPE:
            return await self._checked_stripe_receipt(receipt, parking=parking)
        if receipt.channel is LedgerChannel.ON_CHAIN:
            return await self._checked_on_chain_receipt(receipt, parking=parking)
        if receipt.channel is LedgerChannel.ALIPAY:
            return await self._checked_alipay_receipt(receipt, parking=parking)
        if receipt.channel is LedgerChannel.GOOGLE_PAY:
            return await self._checked_google_pay_receipt(receipt, parking=parking)
        return receipt

    async def _checked_stripe_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        parking: bool,
    ) -> ChannelReceipt:
        """Replace a Stripe payload with the authority outcome.

        ``requires_action`` raises and leaves the ledger pending. A
        mismatch is rejected and is not booked as success. Channel
        failure is copied onto ``channel_succeeded`` so backfill can
        record failure. Parking still does not succeed the row.
        """
        if self._stripe_authority is None:
            raise StripeReceiptUnchecked(
                "Stripe receipt must be checked against the channel authority"
            )
        expected = expected_charge_from_receipt(receipt)
        payment_ref = (
            (expected.payment_intent_id or expected.charge_id or "").strip()
        )
        authority_receipt = (
            await self._stripe_authority.retrieve_receipt(payment_ref)
            if payment_ref
            else None
        )
        verdict = validate_stripe_receipt(expected, authority_receipt)
        if verdict.pending:
            pending_receipt = verdict.receipt
            if pending_receipt is None:
                raise StripeReceiptRejected("requires_action")
            logger.info(
                "ledger_stripe_requires_action",
                idempotency_key=receipt.idempotency_key,
                status=verdict.reason,
                parking=parking,
            )
            raise StripeRequiresAction(pending_receipt)
        if verdict.reason in {
            "missing_receipt",
            "amount_mismatch",
            "amount_unreadable",
            "currency_mismatch",
            "missing_expected_id",
            "payment_intent_mismatch",
            "charge_id_mismatch",
        }:
            logger.info(
                "ledger_stripe_receipt_rejected",
                idempotency_key=receipt.idempotency_key,
                reason=verdict.reason,
            )
            raise StripeReceiptRejected(verdict.reason)
        # Parking ignores channel_succeeded. Backfill applies the
        # authority bit, not the payload bit.
        logger.info(
            "ledger_stripe_receipt_checked",
            idempotency_key=receipt.idempotency_key,
            parking=parking,
            accepted=verdict.accepted,
            failed=verdict.failed,
        )
        return receipt_with_authority_outcome(receipt, verdict)

    async def _checked_on_chain_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        parking: bool,
    ) -> ChannelReceipt:
        """Replace an on-chain payload with the node outcome.

        Pending raises and leaves the ledger pending. A mismatch is
        rejected and is not booked as success. A reverted or failed
        transaction is copied onto ``channel_succeeded`` so backfill
        can record failure. Parking still does not succeed the row.
        A node call failure is not booked as success.
        """
        if self._on_chain_authority is None:
            raise OnChainReceiptUnchecked(
                "On-chain receipt must be checked against the chain node"
            )
        expected = expected_transfer_from_receipt(receipt)
        tx_hash = (expected.tx_hash or "").strip()
        try:
            authority_receipt = (
                await self._on_chain_authority.retrieve_receipt(tx_hash)
                if tx_hash
                else None
            )
        except Exception:
            logger.info(
                "ledger_on_chain_node_unavailable",
                idempotency_key=receipt.idempotency_key,
                parking=parking,
            )
            raise
        verdict = validate_on_chain_receipt(expected, authority_receipt)
        if verdict.pending:
            pending_receipt = verdict.receipt
            if pending_receipt is None:
                raise OnChainReceiptRejected("pending")
            logger.info(
                "ledger_on_chain_unconfirmed",
                idempotency_key=receipt.idempotency_key,
                status=verdict.reason,
                parking=parking,
            )
            raise OnChainUnconfirmed(pending_receipt)
        if verdict.reason in {
            "missing_receipt",
            "amount_mismatch",
            "amount_unreadable",
            "asset_mismatch",
            "missing_expected_id",
            "tx_hash_mismatch",
            "missing_recipient",
            "recipient_mismatch",
        }:
            logger.info(
                "ledger_on_chain_receipt_rejected",
                idempotency_key=receipt.idempotency_key,
                reason=verdict.reason,
            )
            raise OnChainReceiptRejected(verdict.reason)
        logger.info(
            "ledger_on_chain_receipt_checked",
            idempotency_key=receipt.idempotency_key,
            parking=parking,
            accepted=verdict.accepted,
            failed=verdict.failed,
        )
        return on_chain_receipt_with_authority_outcome(receipt, verdict)

    async def _checked_alipay_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        parking: bool,
    ) -> ChannelReceipt:
        """Replace an Alipay payload with the authority outcome.

        ``WAIT_BUYER_PAY`` raises and leaves the ledger pending. A
        mismatch is rejected and is not booked as success. Channel
        failure is copied onto ``channel_succeeded`` so backfill can
        record failure. Parking still does not succeed the row.
        """
        if self._alipay_authority is None:
            raise AlipayReceiptUnchecked(
                "Alipay receipt must be checked against the channel authority"
            )
        expected = expected_alipay_charge_from_receipt(receipt)
        trade_no = (expected.trade_no or "").strip()
        authority_receipt = (
            await self._alipay_authority.retrieve_receipt(trade_no)
            if trade_no
            else None
        )
        verdict = validate_alipay_receipt(expected, authority_receipt)
        if verdict.pending:
            pending_receipt = verdict.receipt
            if pending_receipt is None:
                raise AlipayReceiptRejected("WAIT_BUYER_PAY")
            logger.info(
                "ledger_alipay_requires_confirmation",
                idempotency_key=receipt.idempotency_key,
                status=verdict.reason,
                parking=parking,
            )
            raise AlipayRequiresConfirmation(pending_receipt)
        if verdict.reason in {
            "missing_receipt",
            "amount_mismatch",
            "amount_unreadable",
            "currency_mismatch",
            "missing_expected_id",
            "trade_no_mismatch",
        }:
            logger.info(
                "ledger_alipay_receipt_rejected",
                idempotency_key=receipt.idempotency_key,
                reason=verdict.reason,
            )
            raise AlipayReceiptRejected(verdict.reason)
        logger.info(
            "ledger_alipay_receipt_checked",
            idempotency_key=receipt.idempotency_key,
            parking=parking,
            accepted=verdict.accepted,
            failed=verdict.failed,
        )
        return alipay_receipt_with_authority_outcome(receipt, verdict)

    async def _checked_google_pay_receipt(
        self,
        receipt: ChannelReceipt,
        *,
        parking: bool,
    ) -> ChannelReceipt:
        """Replace a Google Pay payload with the authority outcome.

        A payment still inside Google Pay raises and leaves the ledger
        pending. A mismatch is rejected and is not booked as success.
        Channel failure is copied onto ``channel_succeeded`` so backfill
        can record failure. Parking still does not succeed the row.
        """
        if self._google_pay_authority is None:
            raise GooglePayReceiptUnchecked(
                "Google Pay receipt must be checked against the channel authority"
            )
        expected = expected_google_pay_charge_from_receipt(receipt)
        payment_id = (expected.payment_id or "").strip()
        kind = (
            "refund"
            if receipt.direction is LedgerDirection.CREDIT
            else "payment"
        )
        if kind == "refund":
            authority_receipt = (
                await self._google_pay_authority.retrieve_refund(payment_id)
                if payment_id
                else None
            )
        else:
            authority_receipt = (
                await self._google_pay_authority.retrieve_receipt(payment_id)
                if payment_id
                else None
            )
        verdict = validate_google_pay_receipt(
            expected, authority_receipt, kind=kind
        )
        if verdict.pending:
            pending_receipt = verdict.receipt
            if pending_receipt is None:
                raise GooglePayReceiptRejected("pending")
            logger.info(
                "ledger_google_pay_requires_confirmation",
                idempotency_key=receipt.idempotency_key,
                status=verdict.reason,
                parking=parking,
            )
            raise GooglePayRequiresConfirmation(pending_receipt)
        if verdict.reason in {
            "missing_receipt",
            "amount_mismatch",
            "amount_unreadable",
            "currency_mismatch",
            "missing_expected_id",
            "payment_id_mismatch",
            "refund_status_on_payment",
            "payment_status_on_refund",
        }:
            logger.info(
                "ledger_google_pay_receipt_rejected",
                idempotency_key=receipt.idempotency_key,
                reason=verdict.reason,
            )
            raise GooglePayReceiptRejected(verdict.reason)
        logger.info(
            "ledger_google_pay_receipt_checked",
            idempotency_key=receipt.idempotency_key,
            parking=parking,
            accepted=verdict.accepted,
            failed=verdict.failed,
        )
        return google_pay_receipt_with_authority_outcome(receipt, verdict)
