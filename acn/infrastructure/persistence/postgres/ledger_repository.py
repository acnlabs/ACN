"""PostgreSQL ledger. Redis is not an implementation of this module.

``insert`` uses ``ON CONFLICT (idempotency_key) DO NOTHING``. When the
caller passes the Unit-of-Work session, this repository does not
commit. That is the same session scope as the settlement outbox.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime
from typing import NoReturn

import structlog
from sqlalchemy import or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import Insert, Update

from ....core.entities.ledger_entry import (
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    LedgerInvariantError,
    RecoveryIntent,
    ensure_insertable,
    receipt_payload_is_empty,
)
from ....core.interfaces.ledger_repository import ILedgerRepository
from ....core.order_cap import (
    ONE_GOOGLE_PAY_DEBIT_INDEX,
    hold_for_manual_review,
    plan_order_booking,
)
from .models import LedgerEntryModel

logger = structlog.get_logger(__name__)

_CHANNEL_EVENT_CONSTRAINT = "uq_ledger_entries_channel_event_id"


def _channel_event_unique_violation(exc: IntegrityError) -> bool:
    """True when PostgreSQL rejected a second row for one channel event."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint == _CHANNEL_EVENT_CONSTRAINT:
        return True
    return _CHANNEL_EVENT_CONSTRAINT in str(orig if orig is not None else exc).lower()


def _raise_if_channel_event_taken(exc: IntegrityError) -> NoReturn:
    if _channel_event_unique_violation(exc):
        raise LedgerChannelEventConflict(
            "channel event already booked to another order"
        ) from exc
    raise exc


def ledger_insert_statement(entry: LedgerEntry) -> Insert:
    """Insert that conflicts on the idempotency key and does not update."""
    ensure_insertable(entry)
    return (
        pg_insert(LedgerEntryModel)
        .values(**_entry_insert_values(entry))
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )


def fail_awaiting_statement(
    *,
    idempotency_key: str,
    recovery_intent: RecoveryIntent,
    failed_at: datetime,
) -> Update:
    """Update predicate is ``status = awaiting_receipt`` only."""
    return (
        update(LedgerEntryModel)
        .where(
            LedgerEntryModel.idempotency_key == idempotency_key,
            LedgerEntryModel.status == LedgerEntryStatus.AWAITING_RECEIPT.value,
            or_(
                LedgerEntryModel.receipt_payload.is_(None),
                LedgerEntryModel.receipt_payload == text("'null'::jsonb"),
            ),
        )
        .values(
            status=LedgerEntryStatus.FAILED.value,
            recovery_intent=recovery_intent.to_dict(),
            failed_at=failed_at,
            updated_at=failed_at,
        )
    )


def _entry_insert_values(entry: LedgerEntry) -> dict[str, object]:
    return {
        "idempotency_key": entry.idempotency_key,
        "channel": entry.channel.value,
        "direction": entry.direction.value,
        "amount": entry.amount,
        "amount_unit": entry.amount_unit,
        "status": entry.status.value,
        "custody_account_id": entry.custody_account_id,
        "payment_task_id": entry.payment_task_id,
        "billing_transaction_id": entry.billing_transaction_id,
        "task_id": entry.task_id,
        "channel_target_ref": entry.channel_target_ref,
        "account_identifier": entry.account_identifier,
        "channel_event_id": entry.channel_event_id,
        "wallet_dispute": entry.wallet_dispute,
        "receipt_payload": (
            None if receipt_payload_is_empty(entry.receipt_payload) else entry.receipt_payload
        ),
        "recovery_intent": (
            entry.recovery_intent.to_dict() if entry.recovery_intent is not None else None
        ),
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
        "failed_at": entry.failed_at,
        "backfilled_at": entry.backfilled_at,
    }


def closed_wallet_dispute_overwrite(stored: object, incoming: object) -> bool:
    """True when a stored closed dispute would be replaced by different content."""
    if not isinstance(stored, dict) or stored.get("status") != "closed":
        return False
    return incoming != stored


def _model_to_entry(row: LedgerEntryModel) -> LedgerEntry:
    intent: RecoveryIntent | None = None
    if row.recovery_intent:
        intent = RecoveryIntent.from_dict(row.recovery_intent)
    payload = None if receipt_payload_is_empty(row.receipt_payload) else row.receipt_payload
    return LedgerEntry(
        idempotency_key=row.idempotency_key,
        channel=LedgerChannel(row.channel),
        direction=LedgerDirection(row.direction),
        amount=row.amount,
        amount_unit=row.amount_unit,
        status=LedgerEntryStatus(row.status),
        custody_account_id=row.custody_account_id,
        payment_task_id=row.payment_task_id,
        billing_transaction_id=row.billing_transaction_id,
        task_id=row.task_id,
        channel_target_ref=row.channel_target_ref,
        account_identifier=getattr(row, "account_identifier", None),
        channel_event_id=getattr(row, "channel_event_id", None),
        wallet_dispute=getattr(row, "wallet_dispute", None),
        receipt_payload=payload,
        recovery_intent=intent,
        created_at=row.created_at,
        updated_at=row.updated_at,
        failed_at=row.failed_at,
        backfilled_at=row.backfilled_at,
    )


class PostgresLedgerRepository(ILedgerRepository):
    """PostgreSQL ``ledger_entries``. Not used when ``DATABASE_URL`` is unset."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def _session_scope(
        self,
        session: AsyncSession | None,
    ) -> AsyncIterator[AsyncSession]:
        """Yield ``session`` unchanged when the caller owns the transaction.

        Same rule as the settlement outbox: an outer session is not
        committed and not closed here. Otherwise open a short session
        and commit it. Billing's repository always commits; this one
        must not, or the ledger row can land without the outbox row.
        """
        if session is not None:
            yield session
            return
        async with self._session_factory() as own_session:
            yield own_session
            await own_session.commit()

    async def insert(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        statement = ledger_insert_statement(entry)
        async with self._session_scope(session) as sess:
            if entry.channel_event_id:
                existing = await sess.execute(
                    select(LedgerEntryModel).where(
                        LedgerEntryModel.channel_event_id == entry.channel_event_id
                    )
                )
                booked = existing.scalar_one_or_none()
                if booked is not None and booked.idempotency_key != entry.idempotency_key:
                    raise LedgerChannelEventConflict(
                        "channel event already booked to another order"
                    )
            try:
                result = await sess.execute(statement)
            except IntegrityError as exc:
                _raise_if_channel_event_taken(exc)
            inserted = result.rowcount == 1
            if not inserted:
                logger.info(
                    "ledger_entry_duplicate_insert",
                    idempotency_key=entry.idempotency_key,
                )
            return inserted

    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel).where(
                    LedgerEntryModel.idempotency_key == idempotency_key
                )
            )
            row = result.scalar_one_or_none()
            return _model_to_entry(row) if row is not None else None

    async def write_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        incoming_status = incoming.get("status") if incoming is not None else None
        values = {
            "wallet_dispute": entry.wallet_dispute,
            "status": entry.status.value,
            "updated_at": entry.updated_at,
        }
        async with self._session_scope(session) as sess:
            current = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.idempotency_key == entry.idempotency_key)
                .with_for_update()
            )
            stored = current.scalar_one_or_none()
            if stored is None:
                raise LedgerEntryNotFound(entry.idempotency_key)
            if closed_wallet_dispute_overwrite(stored.wallet_dispute, entry.wallet_dispute):
                raise LedgerInvariantError("closed wallet dispute cannot be overwritten")
            stmt = update(LedgerEntryModel).where(
                LedgerEntryModel.idempotency_key == entry.idempotency_key
            )
            if incoming_status == "closed":
                stmt = stmt.where(LedgerEntryModel.wallet_dispute["status"].astext == "open")
            else:
                stmt = stmt.where(
                    or_(
                        LedgerEntryModel.wallet_dispute.is_(None),
                        LedgerEntryModel.wallet_dispute["status"].astext != "closed",
                    )
                )
            result = await sess.execute(stmt.values(**values))
            if result.rowcount != 1:
                raise LedgerInvariantError("wallet dispute write lost the race")

    async def cas_open_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> bool:
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        if incoming is None or incoming.get("status") != "open":
            raise LedgerInvariantError("CAS open requires an open wallet dispute")
        values = {
            "wallet_dispute": entry.wallet_dispute,
            "status": entry.status.value,
            "updated_at": entry.updated_at,
        }
        async with self._session_scope(session) as sess:
            stmt = (
                update(LedgerEntryModel)
                .where(LedgerEntryModel.idempotency_key == entry.idempotency_key)
                .where(LedgerEntryModel.wallet_dispute.is_(None))
            )
            if expected_status is not None:
                stmt = stmt.where(LedgerEntryModel.status == expected_status)
            elif entry.status is LedgerEntryStatus.SUSPENDED:
                stmt = stmt.where(
                    LedgerEntryModel.status.in_(
                        (
                            LedgerEntryStatus.AWAITING_RECEIPT.value,
                            LedgerEntryStatus.RECEIPT_UNFILLED.value,
                        )
                    )
                )
            else:
                stmt = stmt.where(LedgerEntryModel.status == entry.status.value)
            result = await sess.execute(stmt.values(**values))
            if result.rowcount == 1:
                return True
            existing = await sess.execute(
                select(LedgerEntryModel).where(
                    LedgerEntryModel.idempotency_key == entry.idempotency_key
                )
            )
            if existing.scalar_one_or_none() is None:
                raise LedgerEntryNotFound(entry.idempotency_key)
            return False

    async def cas_close_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        if incoming is None or incoming.get("status") != "closed":
            raise LedgerInvariantError("CAS close requires a closed wallet dispute")
        values = {
            "wallet_dispute": entry.wallet_dispute,
            "status": entry.status.value,
            "updated_at": entry.updated_at,
        }
        async with self._session_scope(session) as sess:
            stmt = (
                update(LedgerEntryModel)
                .where(LedgerEntryModel.idempotency_key == entry.idempotency_key)
                .where(LedgerEntryModel.wallet_dispute["status"].astext == "open")
            )
            result = await sess.execute(stmt.values(**values))
            if result.rowcount == 1:
                return True
            existing = await sess.execute(
                select(LedgerEntryModel).where(
                    LedgerEntryModel.idempotency_key == entry.idempotency_key
                )
            )
            if existing.scalar_one_or_none() is None:
                raise LedgerEntryNotFound(entry.idempotency_key)
            return False

    async def save(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> None:
        values = _entry_insert_values(entry)
        values.pop("idempotency_key", None)
        values.pop("created_at", None)
        async with self._session_scope(session) as sess:
            current = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.idempotency_key == entry.idempotency_key)
                .with_for_update()
            )
            stored = current.scalar_one_or_none()
            if stored is None:
                raise LedgerEntryNotFound(entry.idempotency_key)
            if closed_wallet_dispute_overwrite(stored.wallet_dispute, entry.wallet_dispute):
                raise LedgerInvariantError("closed wallet dispute cannot be overwritten")
            if entry.channel_event_id:
                existing = await sess.execute(
                    select(LedgerEntryModel).where(
                        LedgerEntryModel.channel_event_id == entry.channel_event_id
                    )
                )
                booked = existing.scalar_one_or_none()
                if booked is not None and booked.idempotency_key != entry.idempotency_key:
                    raise LedgerChannelEventConflict(
                        "channel event already booked to another order"
                    )
            stmt = update(LedgerEntryModel).where(
                LedgerEntryModel.idempotency_key == entry.idempotency_key
            )
            if expected_status is not None:
                stmt = stmt.where(LedgerEntryModel.status == expected_status)
            try:
                result = await sess.execute(stmt.values(**values))
            except IntegrityError as exc:
                _raise_if_channel_event_taken(exc)
            if result.rowcount != 1:
                raise LedgerEntryNotFound(entry.idempotency_key)

    async def list_pending_due(
        self,
        *,
        deadline: datetime,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        pending = (
            LedgerEntryStatus.AWAITING_RECEIPT.value,
            LedgerEntryStatus.RECEIPT_UNFILLED.value,
        )
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel)
                .where(
                    LedgerEntryModel.status.in_(pending),
                    LedgerEntryModel.created_at <= deadline,
                )
                .order_by(LedgerEntryModel.created_at.asc())
            )
            return [_model_to_entry(row) for row in result.scalars().all()]

    async def fail_if_awaiting_receipt(
        self,
        *,
        idempotency_key: str,
        recovery_intent: RecoveryIntent,
        failed_at: datetime,
        session: AsyncSession | None = None,
    ) -> bool:
        statement = fail_awaiting_statement(
            idempotency_key=idempotency_key,
            recovery_intent=recovery_intent,
            failed_at=failed_at,
        )
        async with self._session_scope(session) as sess:
            result = await sess.execute(statement)
            return result.rowcount == 1

    async def list_by_channel(
        self,
        channel: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.channel == channel)
                .order_by(LedgerEntryModel.created_at.asc(), LedgerEntryModel.id.asc())
            )
            return [_model_to_entry(row) for row in result.scalars().all()]

    async def list_by_payment_task_id(
        self,
        payment_task_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        task_id = payment_task_id.strip()
        if not task_id:
            return []
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.payment_task_id == task_id)
                .order_by(LedgerEntryModel.created_at.asc(), LedgerEntryModel.id.asc())
            )
            return [_model_to_entry(row) for row in result.scalars().all()]

    async def list_by_idempotency_keys(
        self,
        keys: Sequence[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        if not keys:
            return []
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.idempotency_key.in_(tuple(keys)))
                .order_by(LedgerEntryModel.created_at.asc(), LedgerEntryModel.id.asc())
            )
            return [_model_to_entry(row) for row in result.scalars().all()]

    async def get_by_channel_event_id(
        self,
        channel_event_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        event_id = channel_event_id.strip()
        if not event_id:
            return None
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(LedgerEntryModel).where(
                    LedgerEntryModel.channel_event_id == event_id
                )
            )
            row = result.scalar_one_or_none()
            return _model_to_entry(row) if row is not None else None

    async def book_capped_receipt(
        self,
        proposal: LedgerEntry,
        *,
        order_amount: str,
        channel_succeeded: bool,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> LedgerEntry:
        task_id = (proposal.payment_task_id or "").strip()
        if not task_id:
            raise LedgerInvariantError("order cap requires a payment task")
        async with self._session_scope(session) as sess:
            await sess.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _order_cap_lock_key(task_id)},
            )
            locked = await sess.execute(
                select(LedgerEntryModel)
                .where(LedgerEntryModel.payment_task_id == task_id)
                .with_for_update()
            )
            rows = [_model_to_entry(row) for row in locked.scalars().all()]
            final = plan_order_booking(
                rows,
                proposal,
                order_amount=order_amount,
                channel_succeeded=channel_succeeded,
                now=now,
            )
            await _persist_capped_entry(sess, final, now=now)
            stored = await sess.execute(
                select(LedgerEntryModel).where(
                    LedgerEntryModel.idempotency_key == final.idempotency_key
                )
            )
            row = stored.scalar_one()
            return _model_to_entry(row)


def _order_cap_lock_key(payment_task_id: str) -> int:
    """Stable signed bigint for ``pg_advisory_xact_lock``."""
    digest = hashlib.sha256(f"order-cap:{payment_task_id}".encode()).digest()
    value = int.from_bytes(digest[:8], "big", signed=False)
    if value >= 2**63:
        value -= 2**64
    return value


def _one_debit_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    name = getattr(orig, "constraint_name", None)
    if name == ONE_GOOGLE_PAY_DEBIT_INDEX:
        return True
    return ONE_GOOGLE_PAY_DEBIT_INDEX in str(orig)


async def _persist_capped_entry(
    sess: AsyncSession,
    final: LedgerEntry,
    *,
    now: datetime,
) -> None:
    if final.channel_event_id:
        existing = await sess.execute(
            select(LedgerEntryModel).where(
                LedgerEntryModel.channel_event_id == final.channel_event_id
            )
        )
        booked = existing.scalar_one_or_none()
        if booked is not None and booked.idempotency_key != final.idempotency_key:
            raise LedgerChannelEventConflict(
                "channel event already booked to another order"
            )
    current = await sess.execute(
        select(LedgerEntryModel).where(
            LedgerEntryModel.idempotency_key == final.idempotency_key
        )
    )
    stored = current.scalar_one_or_none()
    if stored is None and final.status is LedgerEntryStatus.SUCCEEDED:
        pending = deepcopy(final)
        pending.status = LedgerEntryStatus.RECEIPT_UNFILLED
        pending.backfilled_at = None
        pending.wallet_dispute = None
        pending.failed_at = None
        try:
            async with sess.begin_nested():
                await sess.execute(ledger_insert_statement(pending))
                await _update_capped_entry(sess, final)
        except IntegrityError as exc:
            if not _one_debit_violation(exc):
                raise
            held = hold_for_manual_review(final, now=now)
            await _insert_capped_entry(sess, held)
        return
    if stored is None:
        await _insert_capped_entry(sess, final)
        return
    await _update_capped_entry(sess, final)


async def _insert_capped_entry(sess: AsyncSession, entry: LedgerEntry) -> None:
    inserted = await sess.execute(ledger_insert_statement(entry))
    if inserted.rowcount != 1:
        await _update_capped_entry(sess, entry)


async def _update_capped_entry(sess: AsyncSession, entry: LedgerEntry) -> None:
    values = _entry_insert_values(entry)
    values.pop("idempotency_key", None)
    values.pop("created_at", None)
    await sess.execute(
        update(LedgerEntryModel)
        .where(LedgerEntryModel.idempotency_key == entry.idempotency_key)
        .values(**values)
    )
