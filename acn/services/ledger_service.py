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

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog

from ..core.entities.ledger_entry import (
    EXTERNAL_CHANNELS,
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    LedgerInvariantError,
    ensure_insertable,
    normalize_amount,
    recovery_intent_for,
)
from ..core.interfaces.ledger_repository import ILedgerRepository
from ..core.interfaces.settlement_outbox_repository import SettlementEvent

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
    )
    ensure_insertable(entry)
    return entry


class LedgerService:
    """Park, backfill, and expire ledger entries. Does not talk to channels."""

    def __init__(self, repository: ILedgerRepository) -> None:
        self._repository = repository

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
        parked = LedgerEntry(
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
            stored.park_receipt(receipt, now=moment)
            if stored.status is not LedgerEntryStatus.RECEIPT_UNFILLED:
                raise LedgerInvariantError("parking a receipt must not mark success")
            await self._repository.save(stored, session=session)
            logger.info(
                "ledger_receipt_parked_existing",
                idempotency_key=receipt.idempotency_key,
                status=stored.status.value,
            )
            return stored
        if stored.status is LedgerEntryStatus.SUSPENDED:
            stored.park_receipt(receipt, now=moment)
            if stored.status is not LedgerEntryStatus.SUSPENDED:
                raise LedgerInvariantError("a receipt during a hang must not clear the suspension")
            await self._repository.save(stored, session=session)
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
        stored = await self._repository.get_by_idempotency_key(
            receipt.idempotency_key,
            session=session,
        )
        if stored is None:
            raise LedgerEntryNotFound(receipt.idempotency_key)
        if stored.status is LedgerEntryStatus.SUCCEEDED:
            return stored
        stored.apply_backfill(receipt, now=moment)
        await self._repository.save(stored, session=session)
        logger.info(
            "ledger_backfilled",
            idempotency_key=stored.idempotency_key,
            status=stored.status.value,
            channel=stored.channel.value,
        )
        return stored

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
            if row.receipt_payload:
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
