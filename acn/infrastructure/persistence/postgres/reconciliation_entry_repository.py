"""PostgreSQL store for matched ledger reconciliation rows.

Writes ``ledger_reconciliation_entries``. A row is a match, not a
dispute and not a channel registration. ``account_identifier`` may be
NULL because ``ledger_entries`` does not have that column.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ....services.ledger_reconciliation import ReconciliationEntry
from .models import LedgerReconciliationEntryModel

logger = structlog.get_logger(__name__)


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("matched_at must be timezone-aware")


def _to_entry(row: LedgerReconciliationEntryModel) -> ReconciliationEntry:
    return ReconciliationEntry(
        entry_id=row.entry_id,
        channel=row.channel,
        channel_reference=row.channel_reference,
        matched_at=row.matched_at,
        account_identifier=row.account_identifier,
    )


class PostgresReconciliationEntryRepository:
    """Append-only matched pairs. Does not open a network client."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def add(self, entry: ReconciliationEntry) -> None:
        _require_aware(entry.matched_at)
        row = LedgerReconciliationEntryModel(
            entry_id=entry.entry_id,
            channel=entry.channel,
            channel_reference=entry.channel_reference,
            matched_at=entry.matched_at,
            account_identifier=entry.account_identifier,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
        logger.info(
            "ledger_reconciliation_entry_stored",
            entry_id=entry.entry_id,
            channel=entry.channel,
            channel_reference=entry.channel_reference,
            matched_at=entry.matched_at.isoformat(),
        )

    async def list_entries(self) -> Sequence[ReconciliationEntry]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(LedgerReconciliationEntryModel).order_by(
                    LedgerReconciliationEntryModel.matched_at.asc(),
                    LedgerReconciliationEntryModel.id.asc(),
                )
            )
            return tuple(_to_entry(row) for row in result.scalars().all())

    async def latest_matched_at(self, *, channel: str, account_identifier: str) -> datetime | None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(func.max(LedgerReconciliationEntryModel.matched_at)).where(
                    LedgerReconciliationEntryModel.channel == channel,
                    LedgerReconciliationEntryModel.account_identifier == account_identifier,
                )
            )
            value = result.scalar_one_or_none()
            if value is None:
                return None
            return value
