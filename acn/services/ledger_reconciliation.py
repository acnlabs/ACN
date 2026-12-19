"""Ledger reconciliation job (ADR-0017 Decision 15).

Compares ACN business ledger entries with each channel's authoritative
source. Periods are read from the channel listing port (``list_channels``).
This module does not hard-code a cadence per channel type, does not open
network connections, and does not start a timer on import.

Call :meth:`LedgerReconciliationJob.run_once` from tests or from an
external scheduler. Decision 13 recovery is not performed here: a mismatch
is handed to :meth:`DisputeOpener.open_dispute`. Production passes
``WalletDisputeService``, whose ``open_dispute`` writes
``ledger_entries.wallet_dispute`` and suspends the ledger entry. A
mismatch is not booked as money returned to the platform custody account.

The channel registry table is not created here. Periods are read through
:class:`PaymentChannelBindingDirectory`, which calls the Decision 14
repository's ``list_by_agent``. That repository has no global scan, so
the caller passes agent ids. Matched pairs are written through
:class:`ReconciliationEntryStore`. The PostgreSQL store is
``ledger_reconciliation_entries``.

``ledger_entries`` has no ``account_identifier``. :class:`LedgerRepositoryEntryView`
reads rows with :meth:`ILedgerRepository.list_by_channel` and pairs them
on ``channel`` plus ``channel_target_ref``, then ``payment_task_id``,
then ``idempotency_key``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Protocol

import structlog

from ..core.entities.ledger_entry import LedgerEntry as DomainLedgerEntry
from ..core.interfaces.ledger_repository import ILedgerRepository
from ..core.interfaces.payment_channel_binding_repository import (
    IPaymentChannelBindingRepository,
)
from .on_chain_receipt import (
    STATUS_CONFIRMED,
    ExpectedOnChainTransfer,
    FakeOnChainNode,
    OnChainReceipt,
    OnChainReceiptVerdict,
    validate_on_chain_receipt,
)
from .stripe_receipt import (
    STATUS_SUCCEEDED,
    ExpectedStripeCharge,
    FakeStripeAuthority,
    StripeReceipt,
    StripeReceiptVerdict,
    validate_stripe_receipt,
)

logger = structlog.get_logger(__name__)

# Statuses that mean "do not reconcile this binding". Anything else,
# including "active", is reconciled when its own period is due.
_INACTIVE_STATUSES = frozenset({"inactive", "disabled", "closed"})

_ISO_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
_DISPUTE_HOST_PREFIX = "ledger-dispute:"


class LedgerEntryView(Protocol):
    """Read-only ledger port. Tests inject entries; no ledger table is created here."""

    async def list_entries(
        self, *, channel_type: str, account_identifier: str
    ) -> Sequence[LedgerEntry]:
        """Return business entries for one channel binding."""
        ...


class ChannelDirectory(Protocol):
    """Read-only channel listing. This is not a channel registry table."""

    async def list_channels(self) -> Sequence[ChannelListing]:
        """Return channel type, account, period, and status for each binding."""
        ...


class ChannelAuthority(Protocol):
    """Authoritative source for one channel type. Implementations must not do I/O here."""

    async def list_records(self, account_identifier: str) -> Sequence[AuthorityRecord]:
        """Return the channel's own records for one account."""
        ...


class ReconciliationEntryStore(Protocol):
    """Where a matched pair is written. Not a dispute table and not a registry."""

    async def add(self, entry: ReconciliationEntry) -> None:
        """Append one reconciliation result row."""
        ...

    async def list_entries(self) -> Sequence[ReconciliationEntry]:
        """Return every reconciliation result row written so far."""
        ...

    async def latest_matched_at(self, *, channel: str, account_identifier: str) -> datetime | None:
        """Latest match time for one binding, or None if it has never matched."""
        ...


class DisputeOpener(Protocol):
    """Dispute entry. Production passes ``WalletDisputeService``.

    ``open_dispute`` is that service's method: it writes
    ``ledger_entries.wallet_dispute`` and suspends the ledger entry.
    This job does not record a routed-only disposition.
    """

    async def open_dispute(self, entry_id: str, channel: str, reason: str) -> None:
        """Hand one mismatched entry to the dispute path."""
        ...


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """One business ledger row visible to reconciliation.

    ``account_identifier`` is empty when the row came from
    ``ledger_entries``, which has no such column. Pairing then uses
    ``channel_target_ref``, ``payment_task_id``, and ``idempotency_key``.
    """

    entry_id: str
    channel_type: str
    account_identifier: str | None
    amount: str
    direction: str
    channel_reference: str | None = None
    idempotency_key: str | None = None
    payment_task_id: str | None = None
    channel_target_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AuthorityRecord:
    """One record from a channel's authoritative source."""

    channel_reference: str
    amount: str
    direction: str


@dataclass(frozen=True, slots=True)
class ChannelListing:
    """One binding as returned by :meth:`ChannelDirectory.list_channels`."""

    channel_type: str
    account_identifier: str
    reconciliation_period: str | timedelta | None
    status: str


@dataclass(frozen=True, slots=True)
class ReconciliationEntry:
    """Result row for one pair that matched.

    ``account_identifier`` scopes the period clock to a single binding.
    The row does not record a custody-account return.
    """

    entry_id: str
    channel: str
    channel_reference: str
    matched_at: datetime
    account_identifier: str | None = None


@dataclass(frozen=True, slots=True)
class MismatchFlag:
    """A mismatch handed to ``DisputeOpener.open_dispute``.

    ``routed`` means the opener was called. It is not a substitute for
    ``ledger_entries.wallet_dispute``. This flag does not book a custody return.
    """

    entry_id: str
    channel: str
    reason: str
    flagged_at: datetime
    routed: str = "routed"
    returned_to_custody_account: bool = False


@dataclass(frozen=True, slots=True)
class ChannelRun:
    """How one channel row was treated in a single ``run_once`` call."""

    channel_type: str
    account_identifier: str
    reconciliation_period: str
    status: str
    due: bool
    skip_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationRunResult:
    """Outcome of one ``run_once`` call."""

    now: datetime
    channels: tuple[ChannelRun, ...]
    matched: tuple[ReconciliationEntry, ...]
    flagged: tuple[MismatchFlag, ...]


class InMemoryLedgerEntryView:
    """Ledger entries supplied by the caller."""

    def __init__(self, entries: Sequence[LedgerEntry]) -> None:
        self._entries = tuple(entries)

    async def list_entries(
        self, *, channel_type: str, account_identifier: str
    ) -> Sequence[LedgerEntry]:
        return tuple(
            entry
            for entry in self._entries
            if entry.channel_type == channel_type
            and (
                not (entry.account_identifier or "").strip()
                or entry.account_identifier == account_identifier
            )
        )


class InMemoryChannelDirectory:
    """Channel rows supplied by the caller, including each row's period."""

    def __init__(self, channels: Sequence[ChannelListing]) -> None:
        self._channels = tuple(channels)

    async def list_channels(self) -> Sequence[ChannelListing]:
        return self._channels


class PaymentChannelBindingDirectory:
    """Read periods from the Decision 14 binding repository.

    ``IPaymentChannelBindingRepository`` lists bindings per agent and
    does not scan every binding. Pass the agent ids to reconcile.
    ``reconciliation_period`` is copied as stored, including NULL.
    This directory does not register bindings and does not create a table.
    """

    def __init__(
        self,
        repository: IPaymentChannelBindingRepository,
        agent_ids: Sequence[str],
    ) -> None:
        self._repository = repository
        self._agent_ids = agent_ids

    async def list_channels(self) -> Sequence[ChannelListing]:
        listings: list[ChannelListing] = []
        for agent_id in tuple(self._agent_ids):
            bindings = await self._repository.list_by_agent(agent_id)
            for binding in bindings:
                listings.append(
                    ChannelListing(
                        channel_type=binding.channel_type,
                        account_identifier=binding.account_identifier,
                        reconciliation_period=binding.reconciliation_period,
                        status=binding.status,
                    )
                )
        return tuple(listings)


class InMemoryChannelAuthority:
    """Records supplied by the caller. Performs no network I/O."""

    def __init__(
        self,
        records_by_account: Mapping[str, Sequence[AuthorityRecord]] | None = None,
    ) -> None:
        self._records = {
            account: tuple(rows) for account, rows in (records_by_account or {}).items()
        }

    async def list_records(self, account_identifier: str) -> Sequence[AuthorityRecord]:
        return self._records.get(account_identifier, ())


class StripeAuthority(InMemoryChannelAuthority):
    """Injectable Stripe source. Does not call Stripe.

    Reconciliation still reads :meth:`list_records`. Receipt acceptance
    uses :meth:`retrieve_receipt` and :meth:`validate_receipt` so a
    payload cannot mark a charge succeeded by itself.
    """

    def __init__(
        self,
        records_by_account: Mapping[str, Sequence[AuthorityRecord]] | None = None,
        *,
        receipts: Mapping[str, StripeReceipt] | None = None,
        default_status: str = STATUS_SUCCEEDED,
    ) -> None:
        super().__init__(records_by_account)
        self._stripe = FakeStripeAuthority(default_status=default_status)
        for receipt in (receipts or {}).values():
            self._stripe.seed(receipt)

    def seed_receipt(self, receipt: StripeReceipt) -> None:
        self._stripe.seed(receipt)

    async def retrieve_receipt(self, payment_ref: str) -> StripeReceipt | None:
        return await self._stripe.retrieve_receipt(payment_ref)

    def validate_receipt(
        self,
        expected: ExpectedStripeCharge,
        receipt: StripeReceipt | None,
    ) -> StripeReceiptVerdict:
        return validate_stripe_receipt(expected, receipt)

    async def charge_off_session(
        self,
        *,
        amount: str,
        currency: str,
        idempotency_key: str,
        payment_method_id: str | None = None,
        shared_payment_token: str | None = None,
    ) -> StripeReceipt:
        return await self._stripe.charge_off_session(
            amount=amount,
            currency=currency,
            idempotency_key=idempotency_key,
            payment_method_id=payment_method_id,
            shared_payment_token=shared_payment_token,
        )

    @property
    def charge_count(self) -> int:
        return self._stripe.charge_count


class PayPalAuthority(InMemoryChannelAuthority):
    """Injectable PayPal source. Does not call PayPal."""


class OnChainAuthority(InMemoryChannelAuthority):
    """Injectable chain-node source. Does not call an RPC endpoint.

    Reconciliation still reads :meth:`list_records`. Confirmation
    acceptance uses :meth:`retrieve_receipt` and :meth:`validate_receipt`
    so a payload cannot mark a transfer succeeded by itself.
    """

    def __init__(
        self,
        records_by_account: Mapping[str, Sequence[AuthorityRecord]] | None = None,
        *,
        receipts: Mapping[str, OnChainReceipt] | None = None,
        default_status: str = STATUS_CONFIRMED,
    ) -> None:
        super().__init__(records_by_account)
        self._node = FakeOnChainNode(default_status=default_status)
        for receipt in (receipts or {}).values():
            self._node.seed(receipt)

    def seed_receipt(self, receipt: OnChainReceipt) -> None:
        self._node.seed(receipt)

    async def retrieve_receipt(self, tx_hash: str) -> OnChainReceipt | None:
        return await self._node.retrieve_receipt(tx_hash)

    def validate_receipt(
        self,
        expected: ExpectedOnChainTransfer,
        receipt: OnChainReceipt | None,
    ) -> OnChainReceiptVerdict:
        return validate_on_chain_receipt(expected, receipt)

    async def record_transfer(
        self,
        *,
        amount: str,
        asset: str,
        recipient: str,
        idempotency_key: str,
        signer_id: str,
    ) -> OnChainReceipt:
        return await self._node.record_transfer(
            amount=amount,
            asset=asset,
            recipient=recipient,
            idempotency_key=idempotency_key,
            signer_id=signer_id,
        )

    @property
    def transfer_count(self) -> int:
        return self._node.transfer_count


class BackendCreditsAuthority(InMemoryChannelAuthority):
    """Injectable backend credit ledger. Does not call the backend service."""


class InMemoryReconciliationEntryStore:
    """In-memory reconciliation result rows."""

    def __init__(self) -> None:
        self._rows: list[ReconciliationEntry] = []

    async def add(self, entry: ReconciliationEntry) -> None:
        if entry.matched_at.tzinfo is None or entry.matched_at.utcoffset() is None:
            raise ValueError("matched_at must be timezone-aware")
        self._rows.append(entry)

    async def list_entries(self) -> Sequence[ReconciliationEntry]:
        return tuple(self._rows)

    async def latest_matched_at(self, *, channel: str, account_identifier: str) -> datetime | None:
        times = [
            row.matched_at
            for row in self._rows
            if row.channel == channel and row.account_identifier == account_identifier
        ]
        if not times:
            return None
        return max(times)


class LedgerReconciliationJob:
    """Reconcile business ledger entries with each due channel binding."""

    def __init__(
        self,
        *,
        ledger: LedgerEntryView,
        channels: ChannelDirectory,
        authorities: Mapping[str, ChannelAuthority],
        entries: ReconciliationEntryStore,
        disputes: DisputeOpener,
        ledger_service: object | None = None,
    ) -> None:
        self._ledger = ledger
        self._channels = channels
        self._authorities = dict(authorities)
        self._entries = entries
        self._disputes = disputes
        self._ledger_service = ledger_service

    async def run_once(self, now: datetime) -> ReconciliationRunResult:
        """Reconcile every channel whose own period is due at ``now``.

        ``now`` must be timezone-aware. A binding with no prior match is due.
        Otherwise it is due when ``now`` is at or after the last match plus
        the period on that channel row.
        """
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")

        listings = await self._channels.list_channels()
        logger.info(
            "ledger_reconciliation_run_started",
            at=now.isoformat(),
            channels=len(listings),
        )

        channel_runs: list[ChannelRun] = []
        matched: list[ReconciliationEntry] = []
        flagged: list[MismatchFlag] = []
        claimed_unscoped: set[str] = set()
        seen_unscoped: dict[str, LedgerEntry] = {}

        for listing in listings:
            raw_period = listing.reconciliation_period
            period_text = "" if raw_period is None else _period_text(raw_period)
            status = listing.status.strip()
            if status.casefold() in _INACTIVE_STATUSES:
                channel_runs.append(
                    _channel_run(listing, period_text, due=False, skip_reason="inactive")
                )
                continue
            if raw_period is None:
                logger.info(
                    "ledger_reconciliation_missing_period",
                    channel_type=listing.channel_type,
                    account_identifier=listing.account_identifier,
                )
                channel_runs.append(
                    _channel_run(listing, period_text, due=False, skip_reason="missing_period")
                )
                continue
            try:
                period = _parse_period(raw_period)
            except ValueError as exc:
                logger.warning(
                    "ledger_reconciliation_invalid_period",
                    channel_type=listing.channel_type,
                    account_identifier=listing.account_identifier,
                    reconciliation_period=period_text,
                    error=str(exc),
                )
                channel_runs.append(
                    _channel_run(listing, period_text, due=False, skip_reason="invalid_period")
                )
                continue

            last_match = await self._entries.latest_matched_at(
                channel=listing.channel_type,
                account_identifier=listing.account_identifier,
            )
            if last_match is not None and now < last_match + period:
                logger.info(
                    "ledger_reconciliation_not_due",
                    channel_type=listing.channel_type,
                    account_identifier=listing.account_identifier,
                    reconciliation_period=period_text,
                    last_matched_at=last_match.isoformat(),
                )
                channel_runs.append(
                    _channel_run(listing, period_text, due=False, skip_reason="not_due")
                )
                continue

            try:
                new_matched, new_flagged = await self._reconcile_listing(
                    listing,
                    now,
                    claimed_unscoped,
                    seen_unscoped,
                )
            except Exception as exc:
                logger.warning(
                    "ledger_reconciliation_listing_isolated",
                    channel_type=listing.channel_type,
                    account_identifier=listing.account_identifier,
                    error=str(exc),
                )
                channel_runs.append(
                    _channel_run(
                        listing, period_text, due=True, skip_reason="isolated_error"
                    )
                )
                continue
            matched.extend(new_matched)
            flagged.extend(new_flagged)
            channel_runs.append(_channel_run(listing, period_text, due=True, skip_reason=None))

        due_accounts = {
            (run.channel_type, run.account_identifier)
            for run in channel_runs
            if run.due
        }
        for entry_id, entry in seen_unscoped.items():
            if entry_id in claimed_unscoped:
                continue
            account = (entry.account_identifier or "").strip()
            if account and (entry.channel_type, account) not in due_accounts:
                continue
            flagged.append(
                await self._flag(entry.entry_id, entry.channel_type, "missing_on_channel", now)
            )

        logger.info(
            "ledger_reconciliation_run_finished",
            matched=len(matched),
            flagged=len(flagged),
        )
        return ReconciliationRunResult(
            now=now,
            channels=tuple(channel_runs),
            matched=tuple(matched),
            flagged=tuple(flagged),
        )

    async def _reconcile_listing(
        self,
        listing: ChannelListing,
        now: datetime,
        claimed_unscoped: set[str],
        seen_unscoped: dict[str, LedgerEntry],
    ) -> tuple[list[ReconciliationEntry], list[MismatchFlag]]:
        authority = self._authorities.get(listing.channel_type)
        loaded = await self._ledger.list_entries(
            channel_type=listing.channel_type,
            account_identifier=listing.account_identifier,
        )
        if authority is None:
            scoped = _scoped_rows(listing, loaded)
            _remember_unscoped(listing, loaded, seen_unscoped)
            flagged = [
                await self._flag(entry.entry_id, listing.channel_type, "authority_unavailable", now)
                for entry in scoped
            ]
            return [], flagged

        records = await authority.list_records(listing.account_identifier)
        refs = {
            record.channel_reference.strip()
            for record in records
            if record.channel_reference.strip()
        }
        ledger_rows = _select_rows(listing, loaded, refs, claimed_unscoped, seen_unscoped)
        return await self._compare(listing, ledger_rows, records, now)

    async def _compare(
        self,
        listing: ChannelListing,
        ledger_rows: Sequence[LedgerEntry],
        records: Sequence[AuthorityRecord],
        now: datetime,
    ) -> tuple[list[ReconciliationEntry], list[MismatchFlag]]:
        matched: list[ReconciliationEntry] = []
        flagged: list[MismatchFlag] = []
        ledger_by_ref: dict[str, list[LedgerEntry]] = {}

        for entry in ledger_rows:
            reference = (entry.channel_reference or "").strip()
            if not reference:
                flagged.append(
                    await self._flag(
                        entry.entry_id,
                        listing.channel_type,
                        "missing_channel_reference",
                        now,
                    )
                )
                continue
            ledger_by_ref.setdefault(reference, []).append(entry)

        authority_by_ref: dict[str, list[AuthorityRecord]] = {}
        for record in records:
            reference = record.channel_reference.strip()
            if not reference:
                flagged.append(
                    await self._flag(
                        "",
                        listing.channel_type,
                        "authority_missing_reference",
                        now,
                    )
                )
                continue
            authority_by_ref.setdefault(reference, []).append(record)

        for reference in sorted(set(ledger_by_ref) | set(authority_by_ref)):
            left = ledger_by_ref.get(reference, [])
            right = authority_by_ref.get(reference, [])
            if len(left) == 1 and len(right) == 1:
                reason = _mismatch_reason(left[0], right[0])
                if reason is None:
                    saved = ReconciliationEntry(
                        entry_id=left[0].entry_id,
                        channel=listing.channel_type,
                        channel_reference=reference,
                        matched_at=now,
                        account_identifier=listing.account_identifier,
                    )
                    await self._entries.add(saved)
                    matched.append(saved)
                    await self._backfill_matched(left[0])
                    logger.info(
                        "ledger_reconciliation_matched",
                        entry_id=saved.entry_id,
                        channel=saved.channel,
                        channel_reference=saved.channel_reference,
                        matched_at=saved.matched_at.isoformat(),
                        account_identifier=saved.account_identifier,
                    )
                else:
                    flagged.append(
                        await self._flag(left[0].entry_id, listing.channel_type, reason, now)
                    )
                continue
            if not left:
                flagged.append(
                    await self._flag(
                        "",
                        listing.channel_type,
                        f"missing_on_ledger:{reference}",
                        now,
                    )
                )
                continue
            if not right:
                for entry in left:
                    flagged.append(
                        await self._flag(
                            entry.entry_id,
                            listing.channel_type,
                            "missing_on_channel",
                            now,
                        )
                    )
                continue
            for entry in left:
                flagged.append(
                    await self._flag(
                        entry.entry_id,
                        listing.channel_type,
                        "duplicate_reference",
                        now,
                    )
                )

        return matched, flagged

    async def _backfill_matched(self, entry: LedgerEntry) -> None:
        """Backfill a matched pending row under the existing receipt rules."""
        service = self._ledger_service
        if service is None:
            return
        key = (entry.idempotency_key or entry.entry_id or "").strip()
        if not key:
            return
        getter = getattr(service, "get_entry", None)
        backfill = getattr(service, "backfill_from_receipt", None)
        park = getattr(service, "note_receipt_arrived", None)
        if getter is None or backfill is None:
            return
        stored = await getter(key)
        if stored is None:
            return
        if stored.status.value not in {"awaiting_receipt", "receipt_unfilled"}:
            return
        from ..core.entities.ledger_entry import ChannelReceipt

        receipt = ChannelReceipt(
            idempotency_key=stored.idempotency_key,
            channel=stored.channel,
            direction=stored.direction,
            amount=stored.amount,
            channel_succeeded=True,
            custody_account_id=stored.custody_account_id,
            payment_task_id=stored.payment_task_id,
            billing_transaction_id=stored.billing_transaction_id,
            task_id=stored.task_id,
            channel_target_ref=stored.channel_target_ref,
            amount_unit=stored.amount_unit,
            account_identifier=stored.account_identifier,
            channel_event_id=stored.channel_event_id,
        )
        try:
            if stored.status.value == "awaiting_receipt" and park is not None:
                await park(receipt)
            await backfill(receipt)
        except Exception as exc:
            logger.warning(
                "ledger_reconciliation_backfill_skipped",
                entry_id=key,
                error=str(exc),
            )

    async def _flag(self, entry_id: str, channel: str, reason: str, now: datetime) -> MismatchFlag:
        """Flag a mismatch and route it. Never books a custody-account return.

        Stripe, PayPal, and on-chain mismatches stay on this path. Decision 13
        recovery (including a return to the platform custody account) is not
        rewritten here.
        """
        if entry_id.strip():
            try:
                await self._disputes.open_dispute(entry_id, channel, reason)
            except Exception as exc:
                logger.warning(
                    "ledger_reconciliation_dispute_isolated",
                    entry_id=entry_id,
                    channel=channel,
                    reason=reason,
                    error=str(exc),
                )
        else:
            logger.info(
                "ledger_reconciliation_flagged_without_entry",
                channel=channel,
                reason=reason,
            )
        flag = MismatchFlag(
            entry_id=entry_id,
            channel=channel,
            reason=reason,
            flagged_at=now,
            routed="routed",
            returned_to_custody_account=False,
        )
        logger.info(
            "ledger_reconciliation_flagged",
            entry_id=entry_id,
            channel=channel,
            reason=reason,
            returned_to_custody_account=flag.returned_to_custody_account,
        )
        return flag


class LedgerRepositoryEntryView:
    """Read ``ledger_entries`` through :class:`ILedgerRepository`.

    The table has no ``account_identifier``. Each projection leaves that
    field empty and copies ``idempotency_key``, ``payment_task_id``, and
    ``channel_target_ref`` so the job can pair them to a channel record.
    ``channel`` selects the rows.
    """

    def __init__(self, repository: ILedgerRepository) -> None:
        self._repository = repository

    async def list_entries(
        self, *, channel_type: str, account_identifier: str
    ) -> Sequence[LedgerEntry]:
        rows = await self._repository.list_by_channel(channel_type)
        projected = []
        for row in rows:
            item = _projection(row)
            account = (row.account_identifier or "").strip()
            if account and account != account_identifier:
                continue
            if account:
                item = replace(item, account_identifier=account)
            projected.append(item)
        return tuple(projected)


def _projection(row: DomainLedgerEntry) -> LedgerEntry:
    return LedgerEntry(
        entry_id=row.idempotency_key,
        channel_type=row.channel.value,
        account_identifier=row.account_identifier,
        amount=row.amount,
        direction=row.direction.value,
        channel_reference=row.billing_transaction_id or row.channel_target_ref,
        idempotency_key=row.idempotency_key,
        payment_task_id=_real_payment_task_id(row.payment_task_id),
        channel_target_ref=row.channel_target_ref,
    )


def _real_payment_task_id(value: str | None) -> str | None:
    """``payment_task_id`` is the real payment task, not a dispute host."""
    text = (value or "").strip()
    if not text or text.startswith(_DISPUTE_HOST_PREFIX):
        return None
    return text


def _has_account(entry: LedgerEntry) -> bool:
    return bool((entry.account_identifier or "").strip())


def _pairing_keys(entry: LedgerEntry) -> list[str]:
    """Columns used when the ledger row has no account identifier.

    Order is the channel's own reference, then the payment task, then
    the ledger idempotency key. ``channel`` is the listing scope, not a
    reference value.
    """
    keys: list[str] = []
    for value in (
        entry.channel_target_ref,
        _real_payment_task_id(entry.payment_task_id),
        entry.idempotency_key,
        entry.channel_reference,
    ):
        text = (value or "").strip()
        if text and text not in keys:
            keys.append(text)
    return keys


def _scoped_rows(listing: ChannelListing, rows: Sequence[LedgerEntry]) -> list[LedgerEntry]:
    return [
        entry
        for entry in rows
        if entry.channel_type == listing.channel_type
        and _has_account(entry)
        and entry.account_identifier == listing.account_identifier
    ]


def _remember_unscoped(
    listing: ChannelListing,
    rows: Sequence[LedgerEntry],
    seen_unscoped: dict[str, LedgerEntry],
) -> None:
    for entry in rows:
        if entry.channel_type != listing.channel_type or _has_account(entry):
            continue
        seen_unscoped[entry.entry_id] = entry


def _select_rows(
    listing: ChannelListing,
    rows: Sequence[LedgerEntry],
    authority_refs: set[str],
    claimed_unscoped: set[str],
    seen_unscoped: dict[str, LedgerEntry],
) -> list[LedgerEntry]:
    selected = _scoped_rows(listing, rows)
    for entry in rows:
        if entry.channel_type != listing.channel_type or _has_account(entry):
            continue
        seen_unscoped[entry.entry_id] = entry
        if entry.entry_id in claimed_unscoped:
            continue
        hit = next((key for key in _pairing_keys(entry) if key in authority_refs), None)
        if hit is None:
            continue
        claimed_unscoped.add(entry.entry_id)
        selected.append(replace(entry, channel_reference=hit))
    return selected


def _channel_run(
    listing: ChannelListing,
    period_text: str,
    *,
    due: bool,
    skip_reason: str | None,
) -> ChannelRun:
    return ChannelRun(
        channel_type=listing.channel_type,
        account_identifier=listing.account_identifier,
        reconciliation_period=period_text,
        status=listing.status,
        due=due,
        skip_reason=skip_reason,
    )


def _period_text(period: str | timedelta) -> str:
    if isinstance(period, str):
        return period.strip()
    return f"PT{int(period.total_seconds())}S"


def _parse_period(period: str | timedelta) -> timedelta:
    """Accept a caller-supplied duration. No channel type has a built-in length."""
    if isinstance(period, timedelta):
        if period.total_seconds() < 0:
            raise ValueError("reconciliation period must not be negative")
        return period
    text = period.strip().upper()
    if not text:
        raise ValueError("reconciliation period is empty")
    if text.isdigit():
        return timedelta(seconds=int(text))
    match = _ISO_DURATION_RE.fullmatch(text)
    if match is None or all(part is None for part in match.groups()):
        raise ValueError(f"unrecognized reconciliation period: {period}")
    if "T" in text and all(part is None for part in match.groups()[1:]):
        raise ValueError(f"unrecognized reconciliation period: {period}")
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3) or 0)
    seconds = int(match.group(4) or 0)
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _mismatch_reason(entry: LedgerEntry, record: AuthorityRecord) -> str | None:
    reasons: list[str] = []
    try:
        same_amount = Decimal(entry.amount.strip()) == Decimal(record.amount.strip())
    except InvalidOperation:
        reasons.append("amount_unreadable")
    else:
        if not same_amount:
            reasons.append("amount_mismatch")
    if entry.direction.strip().casefold() != record.direction.strip().casefold():
        reasons.append("direction_mismatch")
    if not reasons:
        return None
    return ",".join(reasons)
