"""Wallet-layer dispute path (ADR-0017 Decision 16).

Open a dispute, hang the related ledger entry, and unfreeze it from the
channel result. The dispute body lives on ``ledger_entries.wallet_dispute``.
A real payment task, when one exists, keeps only a reference. This path
does not change ``PaymentTask.status`` and does not replace ADR-0010
task arbitration.

``LedgerEntryStatus.suspended`` is the hang. It is neither success
nor failure, and it is not a pending-confirmation clock.
``open_dispute(entry_id, channel, reason)`` is the reconciliation job's
``DisputeOpener`` port.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

import structlog
from pydantic import BaseModel, Field, model_validator

from ..core.entities.ledger_entry import LedgerEntry, LedgerEntryStatus, LedgerInvariantError
from ..core.interfaces.ledger_repository import ILedgerRepository
from ..core.interfaces.wallet_dispute import (
    EntryPaymentTaskPort,
    LedgerEntrySuspensionPort,
    PaymentTaskDisputePort,
)
from ..protocols.ap2.core import PaymentTaskManager

logger = structlog.get_logger()

WALLET_DISPUTE_KIND = "wallet_ledger"
WALLET_DISPUTE_REF_KIND = "wallet_ledger_ref"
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
_TERMINAL_STATUSES = frozenset({LEDGER_SUCCESS_STATUS, LEDGER_FAILURE_STATUS})
_SIDECAR_PREFIXES = ("by_buyer:", "by_seller:", "audit:", "store_order:")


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
    """Dispute payload stored on ``ledger_entries.wallet_dispute``."""

    kind: Literal["wallet_ledger"] = WALLET_DISPUTE_KIND
    dispute_id: str
    payment_task_id: str | None = None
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
    """Historical host id. New disputes do not create this payment task."""
    return f"{LEDGER_DISPUTE_HOST_PREFIX}{entry_id}"


def real_payment_task_id(value: str | None) -> str | None:
    """Return a real payment task id. A ``ledger-dispute:`` host is not one."""
    text = (value or "").strip()
    if not text or text.startswith(LEDGER_DISPUTE_HOST_PREFIX):
        return None
    return text


def _entry_id_from_host(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text.startswith(LEDGER_DISPUTE_HOST_PREFIX):
        return None
    entry_id = text[len(LEDGER_DISPUTE_HOST_PREFIX) :].strip()
    return entry_id or None


def wallet_dispute_reference(
    *,
    ledger_entry_ids: list[str],
    dispute_ids: list[str],
) -> dict[str, Any]:
    """Payment-task payload that points at ledger disputes. No body fields."""
    return {
        "kind": WALLET_DISPUTE_REF_KIND,
        "ledger_entry_ids": list(ledger_entry_ids),
        "dispute_ids": list(dispute_ids),
    }


def _is_wallet_body(raw: dict[str, Any] | None) -> bool:
    if not raw:
        return False
    return raw.get("kind") == WALLET_DISPUTE_KIND


def _is_wallet_ref(raw: dict[str, Any] | None) -> bool:
    if not raw:
        return False
    return raw.get("kind") == WALLET_DISPUTE_REF_KIND


def _record_from_body(raw: dict[str, Any] | None) -> WalletDisputeRecord | None:
    if not raw:
        return None
    if raw.get("kind") != WALLET_DISPUTE_KIND:
        raise WalletDisputeError("ledger entry already has a dispute this wallet path does not own")
    return WalletDisputeRecord.model_validate(raw)


def _closed_at(record: WalletDisputeRecord) -> datetime | None:
    return record.closed_at


def _same_close_result(
    record: WalletDisputeRecord,
    outcome: str,
    funds_reversed: bool,
) -> bool:
    result = record.channel_result
    if result is None:
        return False
    return result.reported_outcome == outcome and result.funds_reversed is funds_reversed


def _closed_dispute_overwrite(stored: object, incoming: object) -> bool:
    """True when a stored closed dispute would be replaced by different content."""
    if not isinstance(stored, dict) or stored.get("status") != "closed":
        return False
    return incoming != stored


def _prefer_closed(
    current: WalletDisputeRecord | None,
    incoming: WalletDisputeRecord,
) -> WalletDisputeRecord:
    """Close wins. A later close replaces an earlier close."""
    if current is None:
        return incoming
    if current.status == "closed" and incoming.status == "open":
        return current
    if current.status == "closed" and incoming.status == "closed":
        current_closed = _closed_at(current)
        incoming_closed = _closed_at(incoming)
        if current_closed is not None and incoming_closed is not None:
            return incoming if incoming_closed >= current_closed else current
        return incoming if incoming_closed is not None else current
    return incoming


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
    """Open, track, and close a wallet dispute on the ledger entry.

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
        self._copied = False

    async def copy_existing_disputes(self) -> None:
        """Copy Redis wallet-dispute bodies onto ledger rows, then switch.

        Reads stay on the old payment-task or host body until copy and
        the spot-check succeed. After that, payment tasks keep only a
        reference. Host tasks are not created and are not read again.
        """
        if self._copied:
            return
        ledger = self._require_ledger()
        sources = await self._legacy_wallet_disputes()
        expected: list[tuple[str, str]] = []
        refs: dict[str, dict[str, list[str]]] = {}
        for task_id, raw in sources:
            record = WalletDisputeRecord.model_validate(raw)
            entry_ids = [item.strip() for item in record.suspended_entry_ids if item.strip()]
            host_entry = _entry_id_from_host(task_id)
            if host_entry and host_entry not in entry_ids:
                entry_ids.append(host_entry)
            if not entry_ids:
                raise WalletDisputeError(
                    f"wallet dispute on {task_id} has no ledger entry to copy onto"
                )
            derived = len(entry_ids) > 1
            for entry_id in entry_ids:
                row = await ledger.get_by_idempotency_key(entry_id)
                if row is None:
                    raise WalletDisputeError(
                        f"cannot copy dispute onto missing ledger entry {entry_id}"
                    )
                copied = self._copied_record(record, entry_id, derived=derived)
                await self._apply_copied_body(row, copied)
                expected.append((entry_id, copied.dispute_id))
                real_id = real_payment_task_id(task_id)
                if real_id:
                    bucket = refs.setdefault(real_id, {"ledger_entry_ids": [], "dispute_ids": []})
                    if entry_id not in bucket["ledger_entry_ids"]:
                        bucket["ledger_entry_ids"].append(entry_id)
                        bucket["dispute_ids"].append(copied.dispute_id)
                stored = await ledger.get_by_idempotency_key(entry_id)
                if (
                    stored is not None
                    and stored.payment_task_id
                    and stored.payment_task_id.startswith(LEDGER_DISPUTE_HOST_PREFIX)
                ):
                    stored.payment_task_id = None
                    await self._save_row(stored)
        for entry_id, dispute_id in expected:
            row = await ledger.get_by_idempotency_key(entry_id)
            body = _record_from_body(row.wallet_dispute if row is not None else None)
            if body is None or body.dispute_id != dispute_id:
                if body is None or (
                    body.status != "closed" and body.dispute_id != dispute_id
                ):
                    raise WalletDisputeError(
                        f"spot-check failed: ledger entry {entry_id} is missing the copied dispute"
                    )
        for task_id, payload in refs.items():
            await self._write_reference(
                task_id,
                payload["ledger_entry_ids"],
                payload["dispute_ids"],
                required=True,
            )
        self._copied = True
        logger.info(
            "wallet_dispute_copy_completed",
            copied_entries=len(expected),
            referenced_tasks=len(refs),
        )

    async def open_dispute(
        self,
        entry_id: str,
        channel: str,
        reason: str,
        *,
        source: DisputeSource | str = DisputeSource.RECONCILIATION_MISMATCH,
        payment_task_id: str | None = None,
    ) -> None:
        """Hang one ledger entry and write ``wallet_dispute`` on that row.

        Positional arguments match ``DisputeOpener.open_dispute``.
        The default source is a reconciliation mismatch. Pass
        ``source="disputed_settlement"`` for a disputed settlement.
        ``payment_task_id`` overrides the entry lookup port.
        """
        await self._ensure_copied()
        ledger = self._require_ledger()
        entry = _require_text(entry_id, "entry_id")
        why = _require_text(reason, "reason")
        source_value = _coerce_source(source)
        channel_value = _coerce_channel(channel)
        opened_record: WalletDisputeRecord | None = None
        real_task: str | None = None
        for _attempt in range(2):
            row = await ledger.get_by_idempotency_key(entry)
            if row is None:
                raise WalletDisputeError(f"ledger entry not found: {entry}")
            existing = _record_from_body(row.wallet_dispute)
            if existing is not None:
                if existing.status == "closed":
                    raise WalletDisputeError("closed dispute cannot be reopened")
                await self._repair_split(existing, row)
                logger.info(
                    "wallet_dispute_entry_already_open",
                    dispute_id=existing.dispute_id,
                    entry_id=entry,
                    reason=why,
                )
                return

            real_task = await self._real_payment_task_for_entry(
                entry, payment_task_id, row
            )
            if real_task:
                await self._reject_foreign_payment_dispute(real_task)

            expected_status = row.status.value
            dispute_id = str(uuid4())
            terminal = row.status.value in _TERMINAL_STATUSES
            priors: dict[str, str] = {}
            ledger_applied = False
            if not terminal:
                if row.status is LedgerEntryStatus.SUSPENDED:
                    raise WalletDisputeError(
                        f"ledger entry is already suspended: {entry}"
                    )
                prior = row.suspend(now=datetime.now(UTC))
                priors[entry] = prior
                ledger_applied = True
            record = WalletDisputeRecord(
                dispute_id=dispute_id,
                payment_task_id=real_task,
                status="open",
                source=source_value,
                channel=channel_value,
                reason=why,
                suspended_entry_ids=[entry],
                suspended_from=priors,
                entry_suspension=ENTRY_SUSPENDED if ledger_applied else ENTRY_RELEASED,
                ledger_suspension_applied=ledger_applied,
                opened_at=datetime.now(UTC),
            )
            row.wallet_dispute = record.model_dump(mode="json")
            opened = await self._cas_open_row(row, expected_status=expected_status)
            if opened:
                opened_record = record
                break
            stored_existing = await self._load_entry_record(entry)
            if stored_existing is not None and stored_existing.status == "closed":
                raise WalletDisputeError("closed dispute cannot be reopened")
            if stored_existing is not None and stored_existing.status == "open":
                current_row = await ledger.get_by_idempotency_key(entry)
                if current_row is not None:
                    await self._repair_split(stored_existing, current_row)
                logger.info(
                    "wallet_dispute_entry_already_open",
                    dispute_id=stored_existing.dispute_id,
                    entry_id=entry,
                    reason=why,
                )
                return
        if opened_record is None:
            raise WalletDisputeError("dispute was not persisted on the ledger entry")
        dispute_id = opened_record.dispute_id
        stored = await self._load_entry_record(entry)
        if stored is None or stored.dispute_id != dispute_id or stored.status != "open":
            raise WalletDisputeError("dispute was not persisted on the ledger entry")
        if real_task:
            try:
                await self._append_reference(
                    real_task,
                    entry,
                    dispute_id,
                    required=True,
                )
            except Exception as exc:
                try:
                    await self._rollback_failed_open(entry, stored)
                except Exception as rollback_exc:
                    logger.error(
                        "wallet_dispute_open_rollback_failed",
                        entry_id=entry,
                        dispute_id=dispute_id,
                        payment_task_id=real_task,
                        error=str(rollback_exc),
                    )
                    raise WalletDisputeError(
                        "failed to write dispute reference and could not "
                        "roll back the ledger dispute"
                    ) from rollback_exc
                raise WalletDisputeError(
                    f"failed to write dispute reference on payment task {real_task}"
                ) from exc
        logger.info(
            "wallet_dispute_opened",
            dispute_id=stored.dispute_id,
            payment_task_id=real_task,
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
        """Read the wallet dispute from the ledger entry."""
        await self._ensure_copied()
        resolved = await self._resolve_entry_ids(payment_task_id, entry_id)
        if not resolved:
            return None
        records = []
        for item in resolved:
            record = await self._load_entry_record(item)
            if record is not None:
                records.append(record)
        if not records:
            return None
        for record in records:
            if record.status == "open":
                return record
        return records[0]

    async def close_dispute(
        self,
        payment_task_id: str | None = None,
        *,
        reported_outcome: str,
        funds_reversed: bool,
        entry_id: str | None = None,
    ) -> WalletDisputeRecord:
        """Unfreeze the hung entry and book the channel result.

        The channel is the one stored when the dispute was opened.
        External channels are not booked as a return to the escrow account.
        """
        await self._ensure_copied()
        outcome = _require_text(reported_outcome, "reported_outcome")
        resolved = await self._resolve_entry_ids(payment_task_id, entry_id)
        if not resolved:
            raise WalletDisputeError("wallet dispute is not open")
        closed: WalletDisputeRecord | None = None
        saw_closed = False
        for item in resolved:
            current = await self._load_entry_record(item)
            if current is None:
                continue
            if current.status == "closed":
                saw_closed = True
                if _same_close_result(current, outcome, funds_reversed):
                    closed = current
                    continue
                raise WalletDisputeError("dispute close conflict")
            if current.status != "open":
                continue
            closed = await self._close_one(item, current, outcome, funds_reversed)
        if closed is None:
            if saw_closed:
                raise WalletDisputeError("dispute close conflict")
            raise WalletDisputeError("wallet dispute is not open")
        return closed

    async def _close_one(
        self,
        entry_id: str,
        current: WalletDisputeRecord,
        outcome: str,
        funds_reversed: bool,
    ) -> WalletDisputeRecord:
        ledger = self._require_ledger()
        row = await ledger.get_by_idempotency_key(entry_id)
        if row is None:
            raise WalletDisputeError(f"ledger entry not found: {entry_id}")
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
        if current.ledger_suspension_applied and row.status is LedgerEntryStatus.SUSPENDED:
            prior = current.suspended_from.get(entry_id)
            if not prior:
                raise WalletDisputeError(f"missing prior status for ledger entry {entry_id}")
            row.release_suspension(prior_status=prior, now=datetime.now(UTC))
        row.wallet_dispute = closed.model_dump(mode="json")
        won = await self._cas_close_row(row)
        stored = await self._load_entry_record(entry_id)
        if not won:
            if stored is not None and stored.status == "closed":
                if _same_close_result(stored, outcome, funds_reversed):
                    return stored
                raise WalletDisputeError("dispute close conflict")
            raise WalletDisputeError("closed dispute was not persisted on the ledger entry")
        if stored is None or stored.status != "closed":
            raise WalletDisputeError("closed dispute was not persisted on the ledger entry")
        real_task = real_payment_task_id(current.payment_task_id)
        if real_task:
            await self._append_reference(real_task, entry_id, stored.dispute_id)
        logger.info(
            "wallet_dispute_closed",
            dispute_id=stored.dispute_id,
            payment_task_id=real_task,
            channel=stored.channel.value,
            disposition=result.disposition,
            returned_to_escrow_account=result.returned_to_escrow_account,
            entry_suspension=stored.entry_suspension,
        )
        return stored

    async def _ensure_copied(self) -> None:
        if self._copied:
            return
        if self._ledger is None:
            raise WalletDisputeError(
                "wallet dispute requires a durable ledger; Redis is not the authority"
            )
        await self.copy_existing_disputes()

    def _require_ledger(self) -> ILedgerRepository:
        if self._ledger is None:
            raise WalletDisputeError(
                "wallet dispute requires a durable ledger; Redis is not the authority"
            )
        return self._ledger

    async def _legacy_wallet_disputes(self) -> list[tuple[str, dict[str, Any]]]:
        manager = self._payment_tasks
        if manager is None:
            return []
        found: list[tuple[str, dict[str, Any]]] = []
        async for raw_key in manager.redis.scan_iter(f"{manager._prefix}*"):
            key = raw_key if isinstance(raw_key, str) else raw_key.decode()
            suffix = key[len(manager._prefix) :]
            if suffix.startswith(_SIDECAR_PREFIXES):
                continue
            task = await manager.get_task(suffix)
            if task is None or not task.dispute:
                continue
            if task.dispute.get("kind") != WALLET_DISPUTE_KIND:
                continue
            found.append((task.task_id, dict(task.dispute)))
        return found

    def _copied_record(
        self,
        record: WalletDisputeRecord,
        entry_id: str,
        *,
        derived: bool,
    ) -> WalletDisputeRecord:
        dispute_id = f"{record.dispute_id}:{entry_id}" if derived else record.dispute_id
        prior = record.suspended_from.get(entry_id)
        payload = record.model_dump()
        payload.update(
            {
                "dispute_id": dispute_id,
                "payment_task_id": real_payment_task_id(record.payment_task_id),
                "suspended_entry_ids": [entry_id],
                "suspended_from": {entry_id: prior} if prior else {},
            }
        )
        return WalletDisputeRecord.model_validate(payload)

    async def _apply_copied_body(self, row: LedgerEntry, incoming: WalletDisputeRecord) -> None:
        current = None
        if row.wallet_dispute:
            current = _record_from_body(row.wallet_dispute)
        chosen = _prefer_closed(current, incoming)
        if (
            current is not None
            and current.status == "closed"
            and incoming.status == "open"
        ):
            return
        if (
            current is not None
            and current.dispute_id == chosen.dispute_id
            and current.status == chosen.status
            and current.status == "closed"
        ):
            return
        if (
            current is not None
            and current.status == "open"
            and chosen.status == "open"
            and current.dispute_id == chosen.dispute_id
        ):
            return
        row.wallet_dispute = chosen.model_dump(mode="json")
        await self._write_row(row)

    async def _refuse_closed_overwrite(self, row: LedgerEntry) -> None:
        ledger = self._require_ledger()
        stored = await ledger.get_by_idempotency_key(row.idempotency_key)
        if stored is None:
            return
        if _closed_dispute_overwrite(stored.wallet_dispute, row.wallet_dispute):
            raise WalletDisputeError("closed dispute cannot be overwritten")

    async def _save_row(self, row: LedgerEntry) -> None:
        await self._refuse_closed_overwrite(row)
        ledger = self._require_ledger()
        try:
            await ledger.save(row)
        except LedgerInvariantError as exc:
            raise WalletDisputeError(str(exc)) from exc

    async def _cas_open_row(
        self,
        row: LedgerEntry,
        *,
        expected_status: str | None = None,
    ) -> bool:
        ledger = self._require_ledger()
        cas_open = getattr(ledger, "cas_open_wallet_dispute", None)
        try:
            if callable(cas_open):
                return bool(await cas_open(row, expected_status=expected_status))
            await self._write_row(row)
            return True
        except TypeError:
            if callable(cas_open):
                return bool(await cas_open(row))
            raise
        except LedgerInvariantError as exc:
            raise WalletDisputeError(str(exc)) from exc

    async def _cas_close_row(self, row: LedgerEntry) -> bool:
        ledger = self._require_ledger()
        cas_close = getattr(ledger, "cas_close_wallet_dispute", None)
        try:
            if callable(cas_close):
                return bool(await cas_close(row))
            await self._write_row(row)
            stored = await self._load_entry_record(row.idempotency_key)
            return stored is not None and stored.status == "closed"
        except LedgerInvariantError as exc:
            raise WalletDisputeError(str(exc)) from exc

    async def _write_row(self, row: LedgerEntry) -> None:
        await self._refuse_closed_overwrite(row)
        ledger = self._require_ledger()
        writer = getattr(ledger, "write_wallet_dispute", None)
        try:
            if callable(writer):
                await writer(row)
            else:
                await ledger.save(row)
        except LedgerInvariantError as exc:
            raise WalletDisputeError(str(exc)) from exc

    async def _load_entry_record(self, entry_id: str) -> WalletDisputeRecord | None:
        ledger = self._require_ledger()
        row = await ledger.get_by_idempotency_key(entry_id)
        if row is None:
            return None
        return _record_from_body(row.wallet_dispute)

    async def _real_payment_task_for_entry(
        self,
        entry_id: str,
        explicit: str | None,
        row: LedgerEntry,
    ) -> str | None:
        chosen = real_payment_task_id(explicit)
        if chosen:
            return chosen
        if self._entry_tasks is not None:
            found = real_payment_task_id(
                await self._entry_tasks.payment_task_id_for_entry(entry_id)
            )
            if found:
                return found
        return real_payment_task_id(row.payment_task_id)

    async def _reject_foreign_payment_dispute(self, payment_task_id: str) -> None:
        try:
            raw = await self._disputes.read_dispute(payment_task_id)
        except WalletDisputeError:
            return
        if not raw:
            return
        if _is_wallet_body(raw) or _is_wallet_ref(raw):
            return
        raise WalletDisputeError(
            "payment task already has a dispute this wallet path does not own"
        )

    async def _append_reference(
        self,
        payment_task_id: str,
        entry_id: str,
        dispute_id: str,
        *,
        required: bool = False,
    ) -> None:
        entry_ids = [entry_id]
        dispute_ids = [dispute_id]
        try:
            raw = await self._disputes.read_dispute(payment_task_id)
        except WalletDisputeError:
            raw = None
        if _is_wallet_ref(raw) and raw is not None:
            entry_ids = list(raw.get("ledger_entry_ids") or [])
            dispute_ids = list(raw.get("dispute_ids") or [])
            if entry_id not in entry_ids:
                entry_ids.append(entry_id)
                dispute_ids.append(dispute_id)
        await self._write_reference(
            payment_task_id,
            entry_ids,
            dispute_ids,
            required=required,
        )

    async def _rollback_failed_open(
        self,
        entry_id: str,
        record: WalletDisputeRecord,
    ) -> None:
        """Clear a just-opened ledger dispute after the reference write failed."""
        ledger = self._require_ledger()
        row = await ledger.get_by_idempotency_key(entry_id)
        if row is None:
            raise WalletDisputeError(
                f"cannot roll back dispute on missing ledger entry {entry_id}"
            )
        current = _record_from_body(row.wallet_dispute)
        if current is None or current.dispute_id != record.dispute_id:
            return
        if record.ledger_suspension_applied and row.status is LedgerEntryStatus.SUSPENDED:
            prior = record.suspended_from.get(entry_id)
            if not prior:
                raise WalletDisputeError(
                    f"missing prior status for ledger entry {entry_id}"
                )
            row.release_suspension(prior_status=prior, now=datetime.now(UTC))
        row.wallet_dispute = None
        await self._write_row(row)
        restored = await ledger.get_by_idempotency_key(entry_id)
        leftover = _record_from_body(
            restored.wallet_dispute if restored is not None else None
        )
        if leftover is not None and leftover.status == "open":
            raise WalletDisputeError(
                f"ledger dispute on {entry_id} is still open after rollback"
            )

    async def _write_reference(
        self,
        payment_task_id: str,
        entry_ids: list[str],
        dispute_ids: list[str],
        *,
        required: bool,
    ) -> None:
        payload = wallet_dispute_reference(
            ledger_entry_ids=entry_ids,
            dispute_ids=dispute_ids,
        )
        try:
            await self._disputes.write_dispute(payment_task_id, payload)
        except Exception as exc:
            logger.warning(
                "wallet_dispute_reference_write_failed",
                payment_task_id=payment_task_id,
                error=str(exc),
            )
            if required:
                raise WalletDisputeError(
                    f"failed to write dispute reference on payment task {payment_task_id}"
                ) from exc

    async def _resolve_entry_ids(
        self,
        payment_task_id: str | None,
        entry_id: str | None,
    ) -> list[str]:
        explicit_entry = (entry_id or "").strip() or None
        explicit_task = (payment_task_id or "").strip() or None
        if explicit_entry:
            return [explicit_entry]
        if explicit_task is None:
            raise WalletDisputeError("payment_task_id is required")
        host_entry = _entry_id_from_host(explicit_task)
        if host_entry:
            return [host_entry]
        ledger = self._require_ledger()
        row = await ledger.get_by_idempotency_key(explicit_task)
        if row is not None:
            return [explicit_task]
        try:
            raw = await self._disputes.read_dispute(explicit_task)
        except WalletDisputeError:
            raw = None
        if _is_wallet_ref(raw) and raw is not None:
            ids = [str(item).strip() for item in (raw.get("ledger_entry_ids") or []) if str(item).strip()]
            if ids:
                return ids
        if self._entry_tasks is not None:
            mapped_entry = explicit_task
            found = await self._entry_tasks.payment_task_id_for_entry(mapped_entry)
            if found:
                return [mapped_entry]
        return [explicit_task]

    async def _repair_split(self, current: WalletDisputeRecord, row: LedgerEntry) -> None:
        """Re-hang the entry when the body is open but the hang was rolled back."""
        if current.status != "open" or not current.ledger_suspension_applied:
            return
        if row.status is LedgerEntryStatus.SUSPENDED:
            return
        if row.status.value in _TERMINAL_STATUSES:
            return
        row.suspend(now=datetime.now(UTC))
        row.wallet_dispute = current.model_dump(mode="json")
        await self._write_row(row)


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
    "WALLET_DISPUTE_REF_KIND",
    "dispute_host_id",
    "real_payment_task_id",
    "wallet_dispute_reference",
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
