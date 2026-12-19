"""Ports for the wallet-layer dispute path (ADR-0017 Decision 16).

The dispute body lives on ``ledger_entries.wallet_dispute``.
``PaymentTask.dispute`` keeps only a reference when a real payment
task exists. The wallet service does not open Redis itself: tests
inject ``PaymentTaskDisputePort``, and a live ``PaymentTaskManager``
is adapted onto that port.

``suspend_entry`` / ``release_entry`` hang and unfreeze ledger rows.
Suspended is neither success nor failure. These methods do not
implement the pending-confirmation timeout rules in Decision 11–13.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class PaymentTaskDisputePort(ABC):
    """Read and write the existing ``PaymentTask.dispute`` field."""

    @abstractmethod
    async def write_dispute(
        self,
        payment_task_id: str,
        dispute: dict[str, Any],
    ) -> None:
        """Store ``dispute`` on the payment task. Raises if the task is missing."""

    @abstractmethod
    async def read_dispute(self, payment_task_id: str) -> dict[str, Any] | None:
        """Return the dispute payload.

        Raises if the payment task does not exist. Returns None when
        the task exists and its dispute field is empty.
        """


class EntryPaymentTaskPort(ABC):
    """Find the payment task that should store a ledger entry's dispute.

    ``DisputeOpener.open_dispute(entry_id, channel, reason)`` does not
    carry a payment task id. This lookup is not a second dispute record.
    """

    @abstractmethod
    async def payment_task_id_for_entry(self, entry_id: str) -> str | None:
        """Return the real payment task id for ``entry_id``, or None.

        A ``ledger-dispute:`` host id is not a payment identity.
        """


class LedgerEntrySuspensionPort(ABC):
    """Hang and unfreeze ledger entries for a wallet dispute.

    Implementations mark the row suspended, not succeeded and not
    failed. ``release_entry`` clears that hang after the channel
    result is booked. No timeout or clawback behavior lives here.
    """

    @abstractmethod
    async def suspend_entry(self, entry_id: str, *, dispute_id: str) -> str | None:
        """Hang ``entry_id`` for ``dispute_id``.

        Return the ledger status to restore, when the row has one.
        That status is not success and not failure.
        """

    @abstractmethod
    async def release_entry(
        self,
        entry_id: str,
        *,
        dispute_id: str,
        prior_status: str | None = None,
    ) -> None:
        """Clear the hang. ``prior_status`` is what a ledger row returns to."""
