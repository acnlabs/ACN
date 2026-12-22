"""In-memory ledger double for unit tests.

This is not a Redis ledger and not the production authority. The
production insert is ``ON CONFLICT (idempotency_key) DO NOTHING``
against the PostgreSQL unique constraint. This double returns the
same boolean so service tests can run without a database.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from copy import deepcopy
from datetime import UTC, datetime

from acn.core.entities.ledger_entry import (
    LedgerChannelEventConflict,
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    LedgerInvariantError,
    RecoveryIntent,
    ensure_insertable,
    receipt_payload_is_empty,
)
from acn.core.interfaces.ledger_repository import ILedgerRepository
from acn.core.order_cap import plan_order_booking


class InMemoryLedgerRepository(ILedgerRepository):
    """Unique on ``idempotency_key``. A second insert is a no-op."""

    def __init__(self) -> None:
        self._rows: dict[str, LedgerEntry] = {}
        self._cap_locks: dict[str, asyncio.Lock] = {}
        self._cap_guard = asyncio.Lock()

    def stored_count(self) -> int:
        return len(self._rows)

    async def insert(
        self,
        entry: LedgerEntry,
        *,
        session: object = None,
    ) -> bool:
        del session
        ensure_insertable(entry)
        if entry.idempotency_key in self._rows:
            return False
        if entry.channel_event_id:
            for stored in self._rows.values():
                if stored.channel_event_id == entry.channel_event_id:
                    raise LedgerChannelEventConflict(
                        "channel event already booked to another order"
                    )
        self._rows[entry.idempotency_key] = deepcopy(entry)
        return True

    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: object = None,
    ) -> LedgerEntry | None:
        del session
        row = self._rows.get(idempotency_key)
        return deepcopy(row) if row is not None else None

    async def save(
        self,
        entry: LedgerEntry,
        *,
        session: object = None,
        expected_status: str | None = None,
    ) -> None:
        del session
        stored = self._rows.get(entry.idempotency_key)
        if stored is None:
            raise LedgerEntryNotFound(entry.idempotency_key)
        if expected_status is not None and stored.status.value != expected_status:
            raise LedgerEntryNotFound(entry.idempotency_key)
        current = stored.wallet_dispute if isinstance(stored.wallet_dispute, dict) else None
        if (
            current is not None
            and current.get("status") == "closed"
            and entry.wallet_dispute != current
        ):
            raise LedgerInvariantError("closed wallet dispute cannot be overwritten")
        if entry.channel_event_id:
            for other in self._rows.values():
                if (
                    other.channel_event_id == entry.channel_event_id
                    and other.idempotency_key != entry.idempotency_key
                ):
                    raise LedgerChannelEventConflict(
                        "channel event already booked to another order"
                    )
        self._rows[entry.idempotency_key] = deepcopy(entry)

    async def write_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: object = None,
    ) -> None:
        del session
        stored = self._rows.get(entry.idempotency_key)
        if stored is None:
            raise LedgerEntryNotFound(entry.idempotency_key)
        current = stored.wallet_dispute if isinstance(stored.wallet_dispute, dict) else None
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        if (
            current is not None
            and current.get("status") == "closed"
            and incoming is not None
            and incoming.get("status") == "open"
        ):
            raise LedgerInvariantError("closed wallet dispute cannot be reopened")
        if (
            current is not None
            and current.get("status") == "closed"
            and incoming != current
        ):
            raise LedgerInvariantError("closed wallet dispute cannot be overwritten")
        stored.wallet_dispute = deepcopy(entry.wallet_dispute)
        stored.status = entry.status
        stored.updated_at = entry.updated_at

    async def cas_open_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: object = None,
        expected_status: str | None = None,
    ) -> bool:
        del session
        stored = self._rows.get(entry.idempotency_key)
        if stored is None:
            raise LedgerEntryNotFound(entry.idempotency_key)
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        if incoming is None or incoming.get("status") != "open":
            raise LedgerInvariantError("CAS open requires an open wallet dispute")
        if stored.wallet_dispute is not None:
            return False
        if expected_status is not None and stored.status.value != expected_status:
            return False
        if expected_status is None and entry.status is LedgerEntryStatus.SUSPENDED:
            if stored.status not in {
                LedgerEntryStatus.AWAITING_RECEIPT,
                LedgerEntryStatus.RECEIPT_UNFILLED,
            }:
                return False
        elif expected_status is None and stored.status is not entry.status:
            return False
        stored.wallet_dispute = deepcopy(entry.wallet_dispute)
        stored.status = entry.status
        stored.updated_at = entry.updated_at
        return True

    async def cas_close_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: object = None,
    ) -> bool:
        del session
        stored = self._rows.get(entry.idempotency_key)
        if stored is None:
            raise LedgerEntryNotFound(entry.idempotency_key)
        incoming = entry.wallet_dispute if isinstance(entry.wallet_dispute, dict) else None
        if incoming is None or incoming.get("status") != "closed":
            raise LedgerInvariantError("CAS close requires a closed wallet dispute")
        current = stored.wallet_dispute if isinstance(stored.wallet_dispute, dict) else None
        if current is None or current.get("status") != "open":
            return False
        stored.wallet_dispute = deepcopy(entry.wallet_dispute)
        stored.status = entry.status
        stored.updated_at = entry.updated_at
        return True

    async def list_pending_due(
        self,
        *,
        deadline: datetime,
        session: object = None,
    ) -> list[LedgerEntry]:
        del session
        pending = (
            LedgerEntryStatus.AWAITING_RECEIPT,
            LedgerEntryStatus.RECEIPT_UNFILLED,
        )
        due = [
            row
            for row in self._rows.values()
            if row.status in pending and row.created_at is not None and row.created_at <= deadline
        ]
        due.sort(key=lambda row: row.created_at or deadline)
        return [deepcopy(row) for row in due]

    async def fail_if_awaiting_receipt(
        self,
        *,
        idempotency_key: str,
        recovery_intent: RecoveryIntent,
        failed_at: datetime,
        session: object = None,
    ) -> bool:
        del session
        stored = self._rows.get(idempotency_key)
        if stored is None or stored.status is not LedgerEntryStatus.AWAITING_RECEIPT:
            return False
        if not receipt_payload_is_empty(stored.receipt_payload):
            return False
        stored.status = LedgerEntryStatus.FAILED
        stored.recovery_intent = recovery_intent
        stored.failed_at = failed_at
        stored.updated_at = failed_at
        return True

    async def list_by_channel(
        self,
        channel: str,
        *,
        session: object = None,
    ) -> list[LedgerEntry]:
        del session
        rows = [row for row in self._rows.values() if row.channel.value == channel]
        rows.sort(key=lambda row: row.created_at or datetime.min.replace(tzinfo=UTC))
        return [deepcopy(row) for row in rows]

    async def list_by_payment_task_id(
        self,
        payment_task_id: str,
        *,
        session: object = None,
    ) -> list[LedgerEntry]:
        del session
        task_id = payment_task_id.strip()
        rows = [row for row in self._rows.values() if row.payment_task_id == task_id]
        rows.sort(key=lambda row: row.created_at or datetime.min.replace(tzinfo=UTC))
        return [deepcopy(row) for row in rows]

    async def list_by_idempotency_keys(
        self,
        keys: Sequence[str],
        *,
        session: object = None,
    ) -> list[LedgerEntry]:
        del session
        return [deepcopy(self._rows[key]) for key in keys if key in self._rows]

    async def book_capped_receipt(
        self,
        proposal: LedgerEntry,
        *,
        order_amount: str,
        channel_succeeded: bool,
        now: datetime,
        session: object = None,
    ) -> LedgerEntry:
        del session
        task_id = (proposal.payment_task_id or proposal.idempotency_key).strip()
        lock = await self._cap_lock(task_id)
        async with lock:
            rows = [
                row
                for row in self._rows.values()
                if row.payment_task_id == proposal.payment_task_id
            ]
            final = plan_order_booking(
                rows,
                proposal,
                order_amount=order_amount,
                channel_succeeded=channel_succeeded,
                now=now,
            )
            self._store_capped(final)
            stored = self._rows[final.idempotency_key]
            return deepcopy(stored)

    async def _cap_lock(self, key: str) -> asyncio.Lock:
        async with self._cap_guard:
            lock = self._cap_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._cap_locks[key] = lock
            return lock

    def _store_capped(self, final: LedgerEntry) -> None:
        if final.channel_event_id:
            for stored in self._rows.values():
                if (
                    stored.channel_event_id == final.channel_event_id
                    and stored.idempotency_key != final.idempotency_key
                ):
                    raise LedgerChannelEventConflict(
                        "channel event already booked to another order"
                    )
        existing = self._rows.get(final.idempotency_key)
        if existing is None and final.status is LedgerEntryStatus.SUCCEEDED:
            pending = deepcopy(final)
            pending.status = LedgerEntryStatus.RECEIPT_UNFILLED
            pending.backfilled_at = None
            pending.wallet_dispute = None
            ensure_insertable(pending)
        elif existing is None:
            ensure_insertable(final)
        self._rows[final.idempotency_key] = deepcopy(final)

    async def get_by_channel_event_id(
        self,
        channel_event_id: str,
        *,
        session: object = None,
    ) -> LedgerEntry | None:
        del session
        event_id = channel_event_id.strip()
        for row in self._rows.values():
            if row.channel_event_id == event_id:
                return deepcopy(row)
        return None
