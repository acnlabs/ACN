"""Wallet-layer dispute path (ADR-0017 Decision 16).

Open a dispute, hang the related ledger entries, and unfreeze them
from the channel result. The only payment-task dispute record is
``PaymentTask.dispute``. This path does not change ``PaymentTask.status``
and does not replace ADR-0010 task arbitration.

``LedgerEntryStatus.suspended`` is the hang. It is neither success
nor failure, and it is not a pending-confirmation clock. The dispute
record keeps the entry ids and the status to restore.
``suspend_entry`` / ``release_entry`` set and clear that hang when a
ledger repository is injected. ``open_dispute(entry_id, channel, reason)``
is the reconciliation job's ``DisputeOpener`` port.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

import structlog
from pydantic import BaseModel, Field, model_validator

from ..core.interfaces.ledger_repository import ILedgerRepository
from ..core.interfaces.wallet_dispute import (
    EntryPaymentTaskPort,
    LedgerEntrySuspensionPort,
    PaymentTaskDisputePort,
)
from ..protocols.ap2.core import PaymentTaskManager

logger = structlog.get_logger()

WALLET_DISPUTE_KIND = "wallet_ledger"
ENTRY_SUSPENDED = "suspended"
ENTRY_RELEASED = "released"
LEDGER_SUCCESS_STATUS = "succeeded"
LEDGER_FAILURE_STATUS = "failed"
ESCROW_ACCOUNT_RETURN = "return_to_escrow_account"

_EXTERNAL_CHANNELS = frozenset({"on_chain", "stripe", "paypal"})
_ESCROW_RETURN_PHRASES = frozenset(
    {
        ESCROW_ACCOUNT_RETURN,
        "returned_to_escrow_account",
        "escrow_return",
        "钱回托管实户",
    }
)


class WalletDisputeError(Exception):
    """The wallet dispute path refused the request."""


class DisputeSource(StrEnum):
    """Why the wallet layer opened the dispute."""

    RECONCILIATION_MISMATCH = "reconciliation_mismatch"
    DISPUTED_SETTLEMENT = "disputed_settlement"


class WalletChannel(StrEnum):
    """Bound channel the disputed entries were booked on."""

    BACKEND_CREDITS = "backend_credits"
    ON_CHAIN = "on_chain"
    STRIPE = "stripe"
    PAYPAL = "paypal"


class ChannelResultRecord(BaseModel):
    """Booked channel result. External channels never return to escrow."""

    reported_outcome: str
    funds_reversed: bool
    disposition: str
    returned_to_escrow_account: bool


class WalletDisputeRecord(BaseModel):
    """Dispute payload stored on ``PaymentTask.dispute``."""

    kind: Literal["wallet_ledger"] = WALLET_DISPUTE_KIND
    dispute_id: str
    payment_task_id: str
    status: Literal["open", "closed"]
    source: DisputeSource
    channel: WalletChannel
    reason: str
    suspended_entry_ids: list[str]
    suspended_from: dict[str, str] = Field(default_factory=dict)
    entry_suspension: Literal["suspended", "released"]
    ledger_suspension_applied: bool = False
    opened_at: datetime
    closed_at: datetime | None = None
    channel_result: ChannelResultRecord | None = None

    @model_validator(mode="after")
    def external_channel_does_not_return_to_escrow(self) -> WalletDisputeRecord:
        result = self.channel_result
        if result is None:
            return self
        if self.channel.value not in _EXTERNAL_CHANNELS:
            return self
        if result.returned_to_escrow_account or result.disposition == ESCROW_ACCOUNT_RETURN:
            raise ValueError("external channel result cannot book a return to the escrow account")
        return self

    @model_validator(mode="after")
    def suspension_is_not_success_or_failure(self) -> WalletDisputeRecord:
        if self.entry_suspension in {LEDGER_SUCCESS_STATUS, LEDGER_FAILURE_STATUS}:
            raise ValueError("entry suspension cannot be success or failure")
        if self.status in {LEDGER_SUCCESS_STATUS, LEDGER_FAILURE_STATUS}:
            raise ValueError("dispute status cannot be success or failure")
        return self


def _looks_like_escrow_return(outcome: str) -> bool:
    text = outcome.strip()
    lowered = text.lower()
    if text in _ESCROW_RETURN_PHRASES or lowered in _ESCROW_RETURN_PHRASES:
        return True
    return "escrow" in lowered and "return" in lowered


def _book_channel_result(
    channel: WalletChannel,
    *,
    reported_outcome: str,
    funds_reversed: bool,
) -> ChannelResultRecord:
    """Map a channel result onto a disposition.

    Platform credits may book ``return_to_escrow_account`` when the
    channel reversed funds. on_chain, stripe, and paypal keep the
    reversal on that channel and never book an escrow-account return.
    This is the close step only; it does not run Decision 13 timeouts.
    """
    if channel.value in _EXTERNAL_CHANNELS:
        if not funds_reversed:
            disposition = "no_fund_movement"
        elif channel == WalletChannel.ON_CHAIN:
            disposition = "on_chain_recovery"
        else:
            disposition = "channel_refund"
        if _looks_like_escrow_return(reported_outcome):
            logger.warning(
                "wallet_dispute_external_escrow_return_ignored",
                channel=channel.value,
                disposition=disposition,
            )
        return ChannelResultRecord(
            reported_outcome=reported_outcome,
            funds_reversed=funds_reversed,
            disposition=disposition,
            returned_to_escrow_account=False,
        )

    if funds_reversed:
        disposition = ESCROW_ACCOUNT_RETURN
        returned = True
    else:
        disposition = "no_fund_movement"
        returned = False
    return ChannelResultRecord(
        reported_outcome=reported_outcome,
        funds_reversed=funds_reversed,
        disposition=disposition,
        returned_to_escrow_account=returned,
    )


def _coerce_source(source: DisputeSource | str) -> DisputeSource:
    try:
        return DisputeSource(source)
    except ValueError as exc:
        raise WalletDisputeError(f"unknown dispute source: {source}") from exc


def _coerce_channel(channel: WalletChannel | str) -> WalletChannel:
    try:
        return WalletChannel(channel)
    except ValueError as exc:
        raise WalletDisputeError(f"unknown channel: {channel}") from exc


class PaymentTaskManagerDisputePort(PaymentTaskDisputePort):
    """Write ``PaymentTask.dispute`` through ``PaymentTaskManager.set_dispute``."""

    def __init__(self, manager: PaymentTaskManager) -> None:
        self._manager = manager

    async def write_dispute(
        self,
        payment_task_id: str,
        dispute: dict[str, Any],
    ) -> None:
        try:
            await self._manager.set_dispute(payment_task_id, dispute)
        except ValueError as exc:
            raise WalletDisputeError(str(exc)) from exc

    async def read_dispute(self, payment_task_id: str) -> dict[str, Any] | None:
        task = await self._manager.get_task(payment_task_id)
        if task is None:
            raise WalletDisputeError(f"payment task not found: {payment_task_id}")
        return task.dispute


class MappingEntryPaymentTasks(EntryPaymentTaskPort):
    """In-memory entry → payment task map. Not a dispute store."""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self._mapping = dict(mapping or {})

    async def payment_task_id_for_entry(self, entry_id: str) -> str | None:
        return self._mapping.get(entry_id)


class WalletDisputeService:
    """Open, track, and close a wallet dispute on ``PaymentTask.dispute``.

    ``open_dispute(entry_id, channel, reason)`` is the reconciliation
    job's ``DisputeOpener`` port. A disputed settlement uses the same
    method with ``source="disputed_settlement"``.
    """

    def __init__(
        self,
        *,
        disputes: PaymentTaskDisputePort,
        suspension: LedgerEntrySuspensionPort | None = None,
        entry_payment_tasks: EntryPaymentTaskPort | None = None,
    ) -> None:
        self._disputes = disputes
        self._suspension = suspension
        self._entry_tasks = entry_payment_tasks

    async def open_dispute(
        self,
        entry_id: str,
        channel: str,
        reason: str,
        *,
        source: DisputeSource | str = DisputeSource.RECONCILIATION_MISMATCH,
        payment_task_id: str | None = None,
    ) -> None:
        """Hang one ledger entry and write ``PaymentTask.dispute``.

        Positional arguments match ``DisputeOpener.open_dispute``.
        The default source is a reconciliation mismatch. Pass
        ``source="disputed_settlement"`` for a disputed settlement.
        ``payment_task_id`` overrides the entry lookup port.
        """
        entry = _require_text(entry_id, "entry_id")
        why = _require_text(reason, "reason")
        source_value = _coerce_source(source)
        channel_value = _coerce_channel(channel)
        task_id = await self._resolve_task_id(entry, payment_task_id)
        existing = await self._load_owned(task_id)
        if existing is not None:
            await self._append_entry(existing, entry, source_value, channel_value, why)
            return

        dispute_id = str(uuid4())
        ledger_applied = self._suspension is not None
        priors: dict[str, str] = {}
        if ledger_applied:
            priors = await self._suspend_all([entry], dispute_id)
        record = WalletDisputeRecord(
            dispute_id=dispute_id,
            payment_task_id=task_id,
            status="open",
            source=source_value,
            channel=channel_value,
            reason=why,
            suspended_entry_ids=[entry],
            suspended_from=priors,
            entry_suspension=ENTRY_SUSPENDED,
            ledger_suspension_applied=ledger_applied,
            opened_at=datetime.now(UTC),
        )
        try:
            stored = await self._persist(record)
        except Exception:
            if ledger_applied:
                await self._rollback_suspend([entry], dispute_id, priors)
            raise
        logger.info(
            "wallet_dispute_opened",
            dispute_id=stored.dispute_id,
            payment_task_id=task_id,
            source=source_value.value,
            channel=channel_value.value,
            entry_id=entry,
            entry_suspension=stored.entry_suspension,
        )

    async def get_dispute(self, payment_task_id: str) -> WalletDisputeRecord | None:
        """Read the wallet dispute back from the payment task."""
        task_id = _require_text(payment_task_id, "payment_task_id")
        return await self._load(task_id)

    async def close_dispute(
        self,
        payment_task_id: str,
        *,
        reported_outcome: str,
        funds_reversed: bool,
    ) -> WalletDisputeRecord:
        """Unfreeze hung entries and book the channel result.

        The channel is the one stored when the dispute was opened.
        External channels are not booked as a return to the escrow account.
        """
        task_id = _require_text(payment_task_id, "payment_task_id")
        outcome = _require_text(reported_outcome, "reported_outcome")
        current = await self._load(task_id)
        if current is None or current.status != "open":
            raise WalletDisputeError("wallet dispute is not open")
        if current.ledger_suspension_applied and self._suspension is None:
            raise WalletDisputeError(
                "dispute suspended ledger entries but no suspension port is configured"
            )

        result = _book_channel_result(
            current.channel,
            reported_outcome=outcome,
            funds_reversed=funds_reversed,
        )
        closed = WalletDisputeRecord.model_validate(
            {
                **current.model_dump(),
                "status": "closed",
                "entry_suspension": ENTRY_RELEASED,
                "closed_at": datetime.now(UTC),
                "channel_result": result.model_dump(),
            }
        )
        if current.ledger_suspension_applied:
            await self._release_all(
                current.suspended_entry_ids,
                current.dispute_id,
                current.suspended_from,
            )
        try:
            stored = await self._persist(closed)
        except Exception:
            if current.ledger_suspension_applied:
                await self._suspend_all(current.suspended_entry_ids, current.dispute_id)
            raise

        logger.info(
            "wallet_dispute_closed",
            dispute_id=stored.dispute_id,
            payment_task_id=task_id,
            channel=stored.channel.value,
            disposition=result.disposition,
            returned_to_escrow_account=result.returned_to_escrow_account,
            entry_suspension=stored.entry_suspension,
        )
        return stored

    async def _resolve_task_id(self, entry_id: str, explicit: str | None) -> str:
        if explicit is not None and explicit.strip():
            return explicit.strip()
        if self._entry_tasks is not None:
            found = await self._entry_tasks.payment_task_id_for_entry(entry_id)
            if found and found.strip():
                return found.strip()
        raise WalletDisputeError(
            "payment task id is required to persist the dispute on PaymentTask.dispute"
        )

    async def _load_owned(self, payment_task_id: str) -> WalletDisputeRecord | None:
        raw = await self._disputes.read_dispute(payment_task_id)
        if not raw:
            return None
        if raw.get("kind") != WALLET_DISPUTE_KIND:
            raise WalletDisputeError(
                "payment task already has a dispute this wallet path does not own"
            )
        return WalletDisputeRecord.model_validate(raw)

    async def _append_entry(
        self,
        current: WalletDisputeRecord,
        entry_id: str,
        source: DisputeSource,
        channel: WalletChannel,
        reason: str,
    ) -> None:
        if current.status != "open":
            raise WalletDisputeError("wallet dispute is already closed")
        if current.source != source:
            raise WalletDisputeError("open dispute source does not match")
        if current.channel != channel:
            raise WalletDisputeError("open dispute channel does not match")
        if entry_id in current.suspended_entry_ids:
            logger.info(
                "wallet_dispute_entry_already_open",
                dispute_id=current.dispute_id,
                entry_id=entry_id,
                reason=reason,
            )
            return
        added: dict[str, str] = {}
        if current.ledger_suspension_applied:
            if self._suspension is None:
                raise WalletDisputeError(
                    "dispute suspended ledger entries but no suspension port is configured"
                )
            added = await self._suspend_all([entry_id], current.dispute_id)
        updated = WalletDisputeRecord.model_validate(
            {
                **current.model_dump(),
                "suspended_entry_ids": [*current.suspended_entry_ids, entry_id],
                "suspended_from": {**current.suspended_from, **added},
                "entry_suspension": ENTRY_SUSPENDED,
            }
        )
        try:
            stored = await self._persist(updated)
        except Exception:
            if current.ledger_suspension_applied:
                await self._rollback_suspend([entry_id], current.dispute_id, added)
            raise
        logger.info(
            "wallet_dispute_entry_added",
            dispute_id=stored.dispute_id,
            payment_task_id=stored.payment_task_id,
            entry_id=entry_id,
            entry_suspension=stored.entry_suspension,
        )

    async def _load(self, payment_task_id: str) -> WalletDisputeRecord | None:
        return await self._load_owned(payment_task_id)

    async def _persist(self, record: WalletDisputeRecord) -> WalletDisputeRecord:
        payload = record.model_dump(mode="json")
        await self._disputes.write_dispute(record.payment_task_id, payload)
        stored = await self._disputes.read_dispute(record.payment_task_id)
        if not stored:
            raise WalletDisputeError("dispute was not persisted on the payment task")
        loaded = WalletDisputeRecord.model_validate(stored)
        if loaded.dispute_id != record.dispute_id or loaded.status != record.status:
            raise WalletDisputeError("persisted dispute does not match the write")
        return loaded

    async def _suspend_all(self, entry_ids: Sequence[str], dispute_id: str) -> dict[str, str]:
        port = self._suspension
        if port is None:
            return {}
        applied: list[str] = []
        priors: dict[str, str] = {}
        try:
            for entry_id in entry_ids:
                prior = await port.suspend_entry(entry_id, dispute_id=dispute_id)
                applied.append(entry_id)
                if prior:
                    priors[entry_id] = prior
        except Exception:
            logger.warning(
                "wallet_dispute_suspend_failed",
                dispute_id=dispute_id,
                applied_entry_ids=applied,
            )
            await self._rollback_suspend(applied, dispute_id, priors)
            raise
        return priors

    async def _release_all(
        self,
        entry_ids: Sequence[str],
        dispute_id: str,
        priors: dict[str, str],
    ) -> None:
        port = self._suspension
        if port is None:
            return
        released: list[str] = []
        try:
            for entry_id in entry_ids:
                await port.release_entry(
                    entry_id,
                    dispute_id=dispute_id,
                    prior_status=priors.get(entry_id),
                )
                released.append(entry_id)
        except Exception:
            logger.warning(
                "wallet_dispute_release_failed",
                dispute_id=dispute_id,
                released_entry_ids=released,
            )
            await self._rollback_release(released, dispute_id)
            raise

    async def _rollback_suspend(
        self,
        entry_ids: Sequence[str],
        dispute_id: str,
        priors: dict[str, str],
    ) -> None:
        port = self._suspension
        if port is None:
            return
        for entry_id in reversed(list(entry_ids)):
            try:
                await port.release_entry(
                    entry_id,
                    dispute_id=dispute_id,
                    prior_status=priors.get(entry_id),
                )
            except Exception as exc:
                logger.warning(
                    "wallet_dispute_suspend_rollback_failed",
                    dispute_id=dispute_id,
                    entry_id=entry_id,
                    error=str(exc),
                )

    async def _rollback_release(self, entry_ids: Sequence[str], dispute_id: str) -> None:
        port = self._suspension
        if port is None:
            return
        for entry_id in reversed(list(entry_ids)):
            try:
                await port.suspend_entry(entry_id, dispute_id=dispute_id)
            except Exception as exc:
                logger.warning(
                    "wallet_dispute_release_rollback_failed",
                    dispute_id=dispute_id,
                    entry_id=entry_id,
                    error=str(exc),
                )


def _require_text(value: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise WalletDisputeError(f"{name} is required")
    return text


class LedgerRepositorySuspension(LedgerEntrySuspensionPort):
    """Hang and unfreeze rows through ``ILedgerRepository``.

    Does not expire pending rows and does not call a channel.
    """

    def __init__(self, repository: ILedgerRepository) -> None:
        self._repository = repository

    async def suspend_entry(self, entry_id: str, *, dispute_id: str) -> str | None:
        entry = await self._repository.get_by_idempotency_key(entry_id)
        if entry is None:
            raise WalletDisputeError(f"ledger entry not found: {entry_id}")
        prior = entry.suspend(now=datetime.now(UTC))
        await self._repository.save(entry)
        logger.info(
            "wallet_dispute_entry_suspended",
            entry_id=entry_id,
            dispute_id=dispute_id,
            prior_status=prior,
            status=entry.status.value,
        )
        return prior

    async def release_entry(
        self,
        entry_id: str,
        *,
        dispute_id: str,
        prior_status: str | None = None,
    ) -> None:
        if not prior_status:
            raise WalletDisputeError(f"missing prior status for ledger entry {entry_id}")
        entry = await self._repository.get_by_idempotency_key(entry_id)
        if entry is None:
            raise WalletDisputeError(f"ledger entry not found: {entry_id}")
        entry.release_suspension(prior_status=prior_status, now=datetime.now(UTC))
        await self._repository.save(entry)
        logger.info(
            "wallet_dispute_entry_released",
            entry_id=entry_id,
            dispute_id=dispute_id,
            status=entry.status.value,
        )


class LedgerEntryPaymentTasks(EntryPaymentTaskPort):
    """Read ``payment_task_id`` off the ledger row. Not a dispute store."""

    def __init__(self, repository: ILedgerRepository) -> None:
        self._repository = repository

    async def payment_task_id_for_entry(self, entry_id: str) -> str | None:
        entry = await self._repository.get_by_idempotency_key(entry_id)
        if entry is None:
            return None
        return entry.payment_task_id


def wallet_dispute_service_for_manager(
    manager: PaymentTaskManager,
    suspension: LedgerEntrySuspensionPort | None = None,
    entry_payment_tasks: EntryPaymentTaskPort | None = None,
) -> WalletDisputeService:
    """Connect the dispute port to an existing payment-task manager."""
    return WalletDisputeService(
        disputes=PaymentTaskManagerDisputePort(manager),
        suspension=suspension,
        entry_payment_tasks=entry_payment_tasks,
    )


# Re-exported so callers can name the hang states without treating
# them as ledger success or failure.
__all__ = [
    "ENTRY_RELEASED",
    "ENTRY_SUSPENDED",
    "ESCROW_ACCOUNT_RETURN",
    "LEDGER_FAILURE_STATUS",
    "LEDGER_SUCCESS_STATUS",
    "ChannelResultRecord",
    "DisputeSource",
    "LedgerEntryPaymentTasks",
    "LedgerRepositorySuspension",
    "PaymentTaskManagerDisputePort",
    "WalletChannel",
    "WalletDisputeError",
    "WalletDisputeRecord",
    "WalletDisputeService",
    "wallet_dispute_service_for_manager",
]
