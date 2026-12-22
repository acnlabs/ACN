"""Ledger repository contract (ADR-0017 Decision 7 and 8).

PostgreSQL is the ledger authority when ``DATABASE_URL`` is set.
There is no Redis implementation. A deployment without PostgreSQL
must refuse the write (see ``NonDurableLedgerRepository``) rather than
store occurrences in Redis and call that the book.

``insert`` participates in the caller's transaction when ``session``
is passed, the same way ``ISettlementOutboxRepository.enqueue`` does.
The settlement path passes the Unit-of-Work session and must not
commit here. Uniqueness is the database constraint plus
``ON CONFLICT DO NOTHING``, not a check-then-insert.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from ..entities.ledger_entry import LedgerEntry, RecoveryIntent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class ILedgerRepository(ABC):
    """Persistence port for ``ledger_entries``."""

    @abstractmethod
    async def insert(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Insert one row. Return False when the idempotency key already exists.

        Must not insert a second row. Must not commit when ``session``
        is provided. Must reject ``status=succeeded``.
        """

    @abstractmethod
    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        """Return the row for ``idempotency_key``, or None."""

    @abstractmethod
    async def save(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Update the existing row. Do not insert. Do not commit an outer session.

        When ``expected_status`` is set, the write applies only if the
        stored status still matches. A stale snapshot must not overwrite
        a later hang or terminal state.

        A stored closed ``wallet_dispute`` must not be reopened or
        replaced by different content. Rewriting the same closed body
        is allowed so other columns can still be saved.
        """

    @abstractmethod
    async def list_pending_due(
        self,
        *,
        deadline: datetime,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        """Return both pending statuses created at or before ``deadline``.

        The caller decides which of the two clocks may fail. This method
        must not itself mark rows failed.
        """

    @abstractmethod
    async def fail_if_awaiting_receipt(
        self,
        *,
        idempotency_key: str,
        recovery_intent: RecoveryIntent,
        failed_at: datetime,
        session: AsyncSession | None = None,
    ) -> bool:
        """Fail the row only while its status is still ``awaiting_receipt``.

        A row that has moved to ``receipt_unfilled``, ``suspended``, or
        any other status is left unchanged. A row that already holds a
        ``receipt_payload`` is left unchanged even if the status write
        that should have left ``awaiting_receipt`` was rejected.
        Return True when this call changed the row.
        """

    @abstractmethod
    async def list_by_channel(
        self,
        channel: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        """Return rows for one channel, oldest first.

        ``ledger_entries`` has no ``account_identifier``. Reconciliation
        pairs these rows with ``idempotency_key``, ``payment_task_id``,
        and ``channel_target_ref``.
        """

    @abstractmethod
    async def list_by_payment_task_id(
        self,
        payment_task_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        """Return rows booked to one payment task, oldest first."""

    @abstractmethod
    async def list_by_idempotency_keys(
        self,
        keys: Sequence[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[LedgerEntry]:
        """Return the rows for these entry ids. Missing keys are omitted."""

    @abstractmethod
    async def get_by_channel_event_id(
        self,
        channel_event_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> LedgerEntry | None:
        """Return the row that already consumed this channel event, if any."""

    @abstractmethod
    async def write_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Persist hang state and ``wallet_dispute`` together.

        Update only dispute fields and status. Preserve receipt,
        channel event id, and other settlement columns from the stored
        row. Refuse to write ``status=open`` over a stored closed
        dispute. A close must land even when ``dispute_id`` is
        unchanged, and only from ``open``.
        """

    @abstractmethod
    async def cas_open_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
        expected_status: str | None = None,
    ) -> bool:
        """Open a dispute only while ``wallet_dispute`` is still empty.

        ``expected_status`` is the status observed before the hang.
        The write must not replace receipt, event id, or a later
        terminal status. Return True when this call wrote the hang
        and the open body. Return False on conflict so the caller
        can reload.
        """

    @abstractmethod
    async def cas_close_wallet_dispute(
        self,
        entry: LedgerEntry,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Close a dispute only while the stored body is still ``open``.

        Return True when this call wrote the closed body. Return False
        when another writer already closed or the row moved.
        """

    @abstractmethod
    async def book_capped_receipt(
        self,
        proposal: LedgerEntry,
        *,
        order_amount: str,
        channel_succeeded: bool,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> LedgerEntry:
        """Book one pay or refund without exceeding the order amount.

        The read of existing rows and the insert or update commit
        together. A receipt that does not fit is stored suspended with
        its payload, not marked succeeded. Replays of a terminal row
        return that row.
        """
