"""Fail-closed ledger for deployments that have no PostgreSQL.

ADR-0017 Decision 8: Redis is not the ledger authority. This object
stores nothing. Every read and write raises.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, NoReturn

from ...core.entities.ledger_entry import LedgerEntry, RecoveryIntent
from ...core.interfaces.ledger_repository import ILedgerRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class LedgerNotDurableError(RuntimeError):
    """Raised when a ledger operation is attempted without PostgreSQL."""


_MESSAGE = (
    "DATABASE_URL is unset. Refusing to persist ledger entries. "
    "Redis is not the ledger authority."
)


class NonDurableLedgerRepository(ILedgerRepository):
    """No-op authority. Not a Redis ledger and not an in-memory book."""

    def _refuse(self) -> NoReturn:
        raise LedgerNotDurableError(_MESSAGE)

    async def insert(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        del entry, session
        self._refuse()

    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        del idempotency_key, session
        self._refuse()

    async def save(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> None:
        del entry, session, expected_status
        self._refuse()

    async def list_pending_due(
        self,
        *,
        deadline: datetime,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        del deadline, session
        self._refuse()

    async def fail_if_awaiting_receipt(
        self,
        *,
        idempotency_key: str,
        recovery_intent: RecoveryIntent,
        failed_at: datetime,
        session: AsyncSession | None = None,
    ) -> bool:
        del idempotency_key, recovery_intent, failed_at, session
        self._refuse()

    async def list_by_channel(
        self,
        channel: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        del channel, session
        self._refuse()

    async def list_by_payment_task_id(
        self,
        payment_task_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        del payment_task_id, session
        self._refuse()

    async def list_by_idempotency_keys(
        self,
        keys: Sequence[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        del keys, session
        self._refuse()

    async def get_by_channel_event_id(
        self,
        channel_event_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        del channel_event_id, session
        self._refuse()

    async def write_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        del entry, session
        self._refuse()

    async def cas_open_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> bool:
        del entry, session, expected_status
        self._refuse()

    async def cas_close_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        del entry, session
        self._refuse()

    async def book_capped_receipt(
        self,
        proposal: LedgerEntry,
        *,
        order_amount: str,
        channel_succeeded: bool,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> LedgerEntry:
        del proposal, order_amount, channel_succeeded, now, session
        self._refuse()
