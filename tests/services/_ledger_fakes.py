"""In-memory ledger double for unit tests.

This is not a Redis ledger and not the production authority. The
production insert is ``ON CONFLICT (idempotency_key) DO NOTHING``
against the PostgreSQL unique constraint. This double returns the
same boolean so service tests can run without a database.
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from datetime import UTC, datetime

from acn.core.entities.ledger_entry import (
    LedgerEntry,
    LedgerEntryNotFound,
    LedgerEntryStatus,
    RecoveryIntent,
    ensure_insertable,
)
from acn.core.interfaces.ledger_repository import ILedgerRepository


class InMemoryLedgerRepository(ILedgerRepository):
    """Unique on ``idempotency_key``. A second insert is a no-op."""

    def __init__(self) -> None:
        self._rows: dict[str, LedgerEntry] = {}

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
    ) -> None:
        del session
        if entry.idempotency_key not in self._rows:
            raise LedgerEntryNotFound(entry.idempotency_key)
        self._rows[entry.idempotency_key] = deepcopy(entry)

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
        if stored.receipt_payload:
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

    async def list_by_idempotency_keys(
        self,
        keys: Sequence[str],
        *,
        session: object = None,
    ) -> list[LedgerEntry]:
        del session
        return [deepcopy(self._rows[key]) for key in keys if key in self._rows]
