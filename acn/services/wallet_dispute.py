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
LEDGER_DISPUTE_HOST_PREFIX = "ledger-dispute:"

_EXTERNAL_CHANNELS = frozenset(
    {"on_chain", "stripe", "paypal", "alipay", "google_pay"}
)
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
    ALIPAY = "alipay"
    GOOGLE_PAY = "google_pay"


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


def dispute_host_id(entry_id: str) -> str:
    """Payment-task id that hosts a dispute when the ledger row has none."""
    return f"{LEDGER_DISPUTE_HOST_PREFIX}{entry_id}"


def real_payment_task_id(value: str | None) -> str | None:
    """Return a real payment task id. A ``ledger-dispute:`` host is not one."""
    text = (value or "").strip()
    if not text or text.startswith(LEDGER_DISPUTE_HOST_PREFIX):
        return None
    return text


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
        return real_payment_task_id(self._mapping.get(entry_id))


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
        payment_tasks: PaymentTaskManager | None = None,
        ledger: ILedgerRepository | None = None,
    ) -> None:
        self._disputes = disputes
        self._suspension = suspension
        self._entry_tasks = entry_payment_tasks
        self._payment_tasks = payment_tasks
        self._ledger = ledger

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
            await self._repair_split(existing)
            await self._append_entry(existing, entry, source_value, channel_value, why)
            return

        dispute_id = str(uuid4())
        ledger_applied = self._suspension is not None
        priors: dict[str, str] = {}
        if ledger_applied and await self._entry_is_terminal(entry):
            ledger_applied = False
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

    async def get_dispute(
        self,
        payment_task_id: str | None = None,
        *,
        entry_id: str | None = None,
    ) -> WalletDisputeRecord | None:
        """Read the wallet dispute back from the payment task.

        ``payment_task_id`` may be a real payment task, a dispute host,
        or a ledger entry id. When the entry has no real payment task,
        the host is ``ledger-dispute:{entry_id}``.
        """
        task_id = await self._resolve_lookup_id(payment_task_id, entry_id)
        return await self._load(task_id)

    async def close_dispute(
        self,
        payment_task_id: str | None = None,
        *,
        reported_outcome: str,
        funds_reversed: bool,
        entry_id: str | None = None,
    ) -> WalletDisputeRecord:
        """Unfreeze hung entries and book the channel result.

        The channel is the one stored when the dispute was opened.
        External channels are not booked as a return to the escrow account.
        Lookup matches ``get_dispute``: real payment task, then host.
        """
        task_id = await self._resolve_lookup_id(payment_task_id, entry_id)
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
                missing_ok=True,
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
        chosen = real_payment_task_id(explicit)
        if chosen:
            return chosen
        found = await self._real_payment_task_for_entry(entry_id)
        if found:
            return found
        created = await self._ensure_credits_dispute_task(entry_id)
        if created:
            return created
        raise WalletDisputeError(
            "payment task id is required to persist the dispute on PaymentTask.dispute"
        )

    async def _real_payment_task_for_entry(self, entry_id: str) -> str | None:
        if self._entry_tasks is not None:
            found = real_payment_task_id(
                await self._entry_tasks.payment_task_id_for_entry(entry_id)
            )
            if found:
                return found
        if self._ledger is not None:
            row = await self._ledger.get_by_idempotency_key(entry_id)
            if row is not None:
                return real_payment_task_id(row.payment_task_id)
        return None

    async def _payment_task_exists(self, task_id: str) -> bool:
        if self._payment_tasks is None:
            return False
        return await self._payment_tasks.get_task(task_id) is not None

    async def _resolve_lookup_id(
        self,
        payment_task_id: str | None,
        entry_id: str | None,
    ) -> str:
        """Find the payment task that stores the dispute.

        Order: real ``payment_task_id`` on the entry, then the existing
        host ``ledger-dispute:{entry_id}``, then create that host.
        A ``ledger-dispute:`` value stored on the entry is ignored.
        """
        explicit_entry = (entry_id or "").strip() or None
        explicit_task = (payment_task_id or "").strip() or None
        if explicit_entry:
            return await self._resolve_task_id(explicit_entry, explicit_task)
        if explicit_task is None:
            raise WalletDisputeError("payment_task_id is required")
        if await self._payment_task_exists(explicit_task):
            return explicit_task
        host_id = dispute_host_id(explicit_task)
        if await self._payment_task_exists(host_id):
            return host_id
        if self._ledger is not None:
            row = await self._ledger.get_by_idempotency_key(explicit_task)
            if row is not None:
                return await self._resolve_task_id(explicit_task, None)
        if self._entry_tasks is not None:
            mapped = real_payment_task_id(
                await self._entry_tasks.payment_task_id_for_entry(explicit_task)
            )
            if mapped:
                return mapped
        return explicit_task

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
        *,
        missing_ok: bool = False,
    ) -> None:
        port = self._suspension
        if port is None:
            return
        released: list[str] = []
        try:
            for entry_id in entry_ids:
                try:
                    await port.release_entry(
                        entry_id,
                        dispute_id=dispute_id,
                        prior_status=priors.get(entry_id),
                    )
                except Exception:
                    if missing_ok and self._ledger is not None:
                        row = await self._ledger.get_by_idempotency_key(entry_id)
                        if row is not None and row.status.value != "suspended":
                            continue
                    raise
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


    async def _entry_is_terminal(self, entry_id: str) -> bool:
        if self._ledger is None:
            return False
        row = await self._ledger.get_by_idempotency_key(entry_id)
        if row is None:
            return False
        return row.status.value in {"succeeded", "failed"}

    async def _repair_split(self, current: WalletDisputeRecord) -> None:
        """Re-hang entries when Redis says open but the ledger was rolled back."""
        if current.status != "open" or self._suspension is None:
            return
        if not current.ledger_suspension_applied:
            return
        for entry_id in current.suspended_entry_ids:
            if self._ledger is not None:
                row = await self._ledger.get_by_idempotency_key(entry_id)
                if row is None or row.status.value == "suspended":
                    continue
                if row.status.value in {"succeeded", "failed"}:
                    continue
            try:
                await self._suspension.suspend_entry(
                    entry_id, dispute_id=current.dispute_id
                )
            except Exception as exc:
                logger.warning(
                    "wallet_dispute_split_repair_failed",
                    dispute_id=current.dispute_id,
                    entry_id=entry_id,
                    error=str(exc),
                )

    async def _ensure_credits_dispute_task(self, entry_id: str) -> str | None:
        """Create the minimum PaymentTask needed to track a credits dispute.

        ADR-0017 keeps the dispute on ``PaymentTask.dispute``. Credits
        ledger rows have no payment task, so this path creates a host
        keyed by the ledger entry. The host id is not written onto
        ``payment_task_id``. It is a dispute host, not a second dispute
        table and not a balance.
        """
        if self._payment_tasks is None or self._ledger is None:
            return None
        row = await self._ledger.get_by_idempotency_key(entry_id)
        if row is None:
            return None
        host_id = dispute_host_id(entry_id)
        existing = await self._payment_tasks.get_task(host_id)
        if existing is not None:
            return host_id
        from ..protocols.ap2.core import PaymentTask, PaymentTaskStatus

        task = PaymentTask(
            task_id=host_id,
            buyer_agent="ledger-reconciliation",
            seller_agent="ledger-reconciliation",
            task_description="wallet dispute host for a credits ledger entry",
            amount=row.amount,
            currency=row.amount_unit or "credits",
            status=PaymentTaskStatus.CREATED,
            task_metadata={
                "ledger_entry_id": entry_id,
                "channel": row.channel.value,
                "dispute_host": True,
            },
        )
        await self._payment_tasks._save_task(task)
        logger.info(
            "wallet_dispute_credits_host_created",
            entry_id=entry_id,
            payment_task_id=host_id,
        )
        return host_id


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
        if entry.status.value != "suspended":
            logger.info(
                "wallet_dispute_entry_already_unsuspended",
                entry_id=entry_id,
                dispute_id=dispute_id,
                status=entry.status.value,
            )
            return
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
        return real_payment_task_id(entry.payment_task_id)


def wallet_dispute_service_for_manager(
    manager: PaymentTaskManager,
    suspension: LedgerEntrySuspensionPort | None = None,
    entry_payment_tasks: EntryPaymentTaskPort | None = None,
    ledger: ILedgerRepository | None = None,
) -> WalletDisputeService:
    """Connect the dispute port to an existing payment-task manager."""
    return WalletDisputeService(
        disputes=PaymentTaskManagerDisputePort(manager),
        suspension=suspension,
        entry_payment_tasks=entry_payment_tasks,
        payment_tasks=manager,
        ledger=ledger,
    )


# Re-exported so callers can name the hang states without treating
# them as ledger success or failure.
__all__ = [
    "ENTRY_RELEASED",
    "ENTRY_SUSPENDED",
    "ESCROW_ACCOUNT_RETURN",
    "LEDGER_DISPUTE_HOST_PREFIX",
    "LEDGER_FAILURE_STATUS",
    "LEDGER_SUCCESS_STATUS",
    "dispute_host_id",
    "real_payment_task_id",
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
