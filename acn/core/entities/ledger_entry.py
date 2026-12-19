"""ACN wallet ledger entry (ADR-0017).

One row is one occurrence on one payment channel. It is not a balance,
and it is not a custody-account record. There is no custody-account
table in this repository; ``custody_account_id`` is an opaque nullable
identifier when a caller already has one.

Pending confirmation is two statuses, not one ``pending`` value:

- ``awaiting_receipt``: the entry exists and the channel receipt has
  not arrived. A caller-supplied deadline may fail this row.
- ``receipt_unfilled``: the receipt has arrived and the entry is not
  backfilled yet. A deadline must not fail this row.

``succeeded`` is not written because a receipt arrived. Backfill is the
only path that applies the receipt's channel outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum


class LedgerChannel(StrEnum):
    """Payment channel the occurrence was recorded on."""

    STRIPE = "stripe"
    PAYPAL = "paypal"
    BACKEND_CREDITS = "backend_credits"
    ON_CHAIN = "on_chain"


class LedgerDirection(StrEnum):
    """Sign of the occurrence. The amount itself is non-negative."""

    CREDIT = "credit"
    DEBIT = "debit"


class LedgerEntryStatus(StrEnum):
    """Terminal outcome, the two pending-confirmation clocks, and a hang.

    Do not collapse the two pending values into one status. Decision 13
    expires them differently. ``suspended`` is neither success nor
    failure, and it is not one of those clocks.
    """

    AWAITING_RECEIPT = "awaiting_receipt"
    RECEIPT_UNFILLED = "receipt_unfilled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SUSPENDED = "suspended"


class RecoveryTarget(StrEnum):
    """Where a timed-out missing receipt says the occurrence should be chased.

    This is an intent. Nothing here calls Stripe, PayPal, or a chain.
    There is no target that means "return external funds to the custody
    account".
    """

    CREDITS_LEDGER = "credits_ledger"
    ON_CHAIN = "on_chain"
    CHANNEL_REFUND = "channel_refund"


EXTERNAL_CHANNELS = frozenset(
    {
        LedgerChannel.STRIPE,
        LedgerChannel.PAYPAL,
        LedgerChannel.ON_CHAIN,
    }
)


class LedgerInvariantError(ValueError):
    """A write would mark success early, or send an external channel to custody."""


class LedgerEntryNotFound(LookupError):
    """No ledger row exists for this idempotency key."""


class LedgerNotBackfillable(ValueError):
    """The row is not waiting for a receipt to be applied."""


def normalize_amount(amount: str) -> str:
    """Return a non-negative decimal string. Reject floats' binary noise."""
    try:
        value = Decimal(amount)
    except InvalidOperation as exc:
        raise ValueError("amount must be a decimal string") from exc
    if not value.is_finite():
        raise ValueError("amount must be finite")
    if value < 0:
        raise ValueError("amount must be non-negative; direction carries the sign")
    return format(value, "f")


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _require_aware(name: str, value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


@dataclass(frozen=True, slots=True)
class RecoveryIntent:
    """Clawback instruction produced when a receipt never arrived.

    ``returns_to_custody`` is true only for the platform-owned credits
    channel. Stripe, PayPal, and on-chain intents leave
    ``custody_account_id`` empty.
    """

    channel: LedgerChannel
    target: RecoveryTarget
    returns_to_custody: bool
    target_ref: str | None
    custody_account_id: str | None

    def __post_init__(self) -> None:
        channel = LedgerChannel(self.channel)
        target = RecoveryTarget(self.target)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "target_ref", _blank_to_none(self.target_ref))
        object.__setattr__(
            self,
            "custody_account_id",
            _blank_to_none(self.custody_account_id),
        )
        if channel in EXTERNAL_CHANNELS:
            if self.returns_to_custody or self.custody_account_id is not None:
                raise LedgerInvariantError(
                    "external channel recovery must not return to the custody account"
                )
        if channel is LedgerChannel.BACKEND_CREDITS:
            if target is not RecoveryTarget.CREDITS_LEDGER or not self.returns_to_custody:
                raise LedgerInvariantError(
                    "backend credits recovery points at the credits ledger "
                    "and is the platform-owned return to custody"
                )
        elif channel is LedgerChannel.ON_CHAIN:
            if target is not RecoveryTarget.ON_CHAIN:
                raise LedgerInvariantError("on-chain recovery points at a contract or address")
        elif channel in (LedgerChannel.STRIPE, LedgerChannel.PAYPAL):
            if target is not RecoveryTarget.CHANNEL_REFUND or self.target_ref != channel.value:
                raise LedgerInvariantError(
                    "stripe and paypal recovery point at that channel's refund"
                )
        else:
            raise LedgerInvariantError(f"unsupported ledger channel: {channel}")

    def to_dict(self) -> dict[str, str | bool | None]:
        return {
            "channel": self.channel.value,
            "target": self.target.value,
            "returns_to_custody": self.returns_to_custody,
            "target_ref": self.target_ref,
            "custody_account_id": self.custody_account_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, str | bool | None]) -> RecoveryIntent:
        channel = payload.get("channel")
        target = payload.get("target")
        if not isinstance(channel, str) or not isinstance(target, str):
            raise LedgerInvariantError("recovery intent is missing channel or target")
        target_ref = payload.get("target_ref")
        custody_account_id = payload.get("custody_account_id")
        return cls(
            channel=LedgerChannel(channel),
            target=RecoveryTarget(target),
            returns_to_custody=bool(payload.get("returns_to_custody")),
            target_ref=target_ref if isinstance(target_ref, str) else None,
            custody_account_id=(
                custody_account_id if isinstance(custody_account_id, str) else None
            ),
        )


def recovery_intent_for(entry: LedgerEntry) -> RecoveryIntent:
    """Build the channel-specific clawback intent. Does not move funds.

    Platform credits point at the credits ledger and may name the
    custody account. On-chain points at ``channel_target_ref`` (contract
    or address). Stripe and PayPal point at that channel's refund.
    External channels drop any custody identifier that happens to be
    stored on the entry.
    """
    channel = entry.channel
    if channel is LedgerChannel.BACKEND_CREDITS:
        return RecoveryIntent(
            channel=channel,
            target=RecoveryTarget.CREDITS_LEDGER,
            returns_to_custody=True,
            target_ref=None,
            custody_account_id=entry.custody_account_id,
        )
    if channel is LedgerChannel.ON_CHAIN:
        return RecoveryIntent(
            channel=channel,
            target=RecoveryTarget.ON_CHAIN,
            returns_to_custody=False,
            target_ref=entry.channel_target_ref,
            custody_account_id=None,
        )
    if channel in (LedgerChannel.STRIPE, LedgerChannel.PAYPAL):
        return RecoveryIntent(
            channel=channel,
            target=RecoveryTarget.CHANNEL_REFUND,
            returns_to_custody=False,
            target_ref=channel.value,
            custody_account_id=None,
        )
    raise LedgerInvariantError(f"unsupported ledger channel: {channel}")


@dataclass(frozen=True, slots=True)
class ChannelReceipt:
    """Channel result used to park, then backfill, one ledger entry.

    ``channel_succeeded`` is the channel's own outcome. Parking a receipt
    must ignore it. Backfill is what applies it.
    """

    idempotency_key: str
    channel: LedgerChannel
    direction: LedgerDirection
    amount: str
    channel_succeeded: bool
    custody_account_id: str | None = None
    payment_task_id: str | None = None
    billing_transaction_id: str | None = None
    task_id: str | None = None
    channel_target_ref: str | None = None
    amount_unit: str | None = None

    def to_payload(self) -> dict[str, str | bool | None]:
        return {
            "idempotency_key": self.idempotency_key,
            "channel": self.channel.value,
            "direction": self.direction.value,
            "amount": normalize_amount(self.amount),
            "channel_succeeded": self.channel_succeeded,
            "custody_account_id": _blank_to_none(self.custody_account_id),
            "payment_task_id": _blank_to_none(self.payment_task_id),
            "billing_transaction_id": _blank_to_none(self.billing_transaction_id),
            "task_id": _blank_to_none(self.task_id),
            "channel_target_ref": _blank_to_none(self.channel_target_ref),
            "amount_unit": _blank_to_none(self.amount_unit),
        }


@dataclass
class LedgerEntry:
    """One general-ledger occurrence."""

    idempotency_key: str
    channel: LedgerChannel
    direction: LedgerDirection
    amount: str
    status: LedgerEntryStatus
    amount_unit: str | None = None
    custody_account_id: str | None = None
    payment_task_id: str | None = None
    billing_transaction_id: str | None = None
    task_id: str | None = None
    channel_target_ref: str | None = None
    receipt_payload: dict[str, str | bool | None] | None = None
    recovery_intent: RecoveryIntent | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    failed_at: datetime | None = None
    backfilled_at: datetime | None = None

    def __post_init__(self) -> None:
        key = self.idempotency_key.strip()
        if not key:
            raise ValueError("idempotency_key cannot be empty")
        self.idempotency_key = key
        self.channel = LedgerChannel(self.channel)
        self.direction = LedgerDirection(self.direction)
        self.status = LedgerEntryStatus(self.status)
        self.amount = normalize_amount(self.amount)
        self.amount_unit = _blank_to_none(self.amount_unit)
        self.custody_account_id = _blank_to_none(self.custody_account_id)
        self.payment_task_id = _blank_to_none(self.payment_task_id)
        self.billing_transaction_id = _blank_to_none(self.billing_transaction_id)
        self.task_id = _blank_to_none(self.task_id)
        self.channel_target_ref = _blank_to_none(self.channel_target_ref)
        now = datetime.now(UTC)
        self.created_at = _require_aware("created_at", self.created_at) or now
        self.updated_at = _require_aware("updated_at", self.updated_at) or self.created_at
        self.failed_at = _require_aware("failed_at", self.failed_at)
        self.backfilled_at = _require_aware("backfilled_at", self.backfilled_at)
        if self.recovery_intent is not None:
            self.recovery_intent = RecoveryIntent(
                channel=self.recovery_intent.channel,
                target=self.recovery_intent.target,
                returns_to_custody=self.recovery_intent.returns_to_custody,
                target_ref=self.recovery_intent.target_ref,
                custody_account_id=self.recovery_intent.custody_account_id,
            )

    def copy_identifiers_from_receipt(self, receipt: ChannelReceipt) -> None:
        """Copy occurrence facts from a receipt without changing status."""
        self.channel = LedgerChannel(receipt.channel)
        self.direction = LedgerDirection(receipt.direction)
        self.amount = normalize_amount(receipt.amount)
        self.amount_unit = _blank_to_none(receipt.amount_unit)
        self.custody_account_id = _blank_to_none(receipt.custody_account_id)
        self.payment_task_id = _blank_to_none(receipt.payment_task_id)
        self.billing_transaction_id = _blank_to_none(receipt.billing_transaction_id)
        task_id = _blank_to_none(receipt.task_id)
        if task_id is not None:
            self.task_id = task_id
        self.channel_target_ref = _blank_to_none(receipt.channel_target_ref)
        self.receipt_payload = receipt.to_payload()

    def park_receipt(self, receipt: ChannelReceipt, *, now: datetime) -> None:
        """Record that the receipt arrived. This does not succeed the row.

        A hang keeps ``suspended``. The receipt is stored in
        ``receipt_payload`` so release can still backfill it. A rejected
        hang that leaves the row ``awaiting_receipt`` is not this branch.
        """
        if self.status is LedgerEntryStatus.SUSPENDED:
            self._keep_receipt_while_suspended(receipt, now=now)
            return
        if self.status in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
        ):
            return
        aware = _require_aware("now", now)
        if aware is None:
            raise ValueError("now must be timezone-aware")
        self.copy_identifiers_from_receipt(receipt)
        self.status = LedgerEntryStatus.RECEIPT_UNFILLED
        self.backfilled_at = None
        self.updated_at = aware

    def _keep_receipt_while_suspended(self, receipt: ChannelReceipt, *, now: datetime) -> None:
        """Store the receipt without clearing the hang or booking success."""
        aware = _require_aware("now", now)
        if aware is None:
            raise ValueError("now must be timezone-aware")
        self.receipt_payload = receipt.to_payload()
        self.updated_at = aware
        if self.status is not LedgerEntryStatus.SUSPENDED:
            raise LedgerInvariantError("holding a receipt must leave the entry suspended")

    def apply_backfill(self, receipt: ChannelReceipt, *, now: datetime) -> None:
        """Apply the receipt. Success is allowed only from ``channel_succeeded``."""
        if self.status is LedgerEntryStatus.SUCCEEDED:
            return
        if self.status not in (
            LedgerEntryStatus.AWAITING_RECEIPT,
            LedgerEntryStatus.RECEIPT_UNFILLED,
        ):
            raise LedgerNotBackfillable(
                f"cannot backfill ledger entry in status {self.status.value}"
            )
        aware = _require_aware("now", now)
        if aware is None:
            raise ValueError("now must be timezone-aware")
        self.copy_identifiers_from_receipt(receipt)
        self.updated_at = aware
        self.backfilled_at = aware
        if receipt.channel_succeeded:
            self.status = LedgerEntryStatus.SUCCEEDED
            self.failed_at = None
            self.recovery_intent = None
            return
        self.status = LedgerEntryStatus.FAILED
        self.failed_at = aware
        self.recovery_intent = None

    def suspend(self, *, now: datetime) -> str:
        """Hang the row. Return the status to restore.

        Does not mark the row succeeded or failed, and does not start
        the pending-confirmation clocks.
        """
        if self.status is LedgerEntryStatus.SUSPENDED:
            raise LedgerInvariantError("ledger entry is already suspended")
        if self.status in (LedgerEntryStatus.SUCCEEDED, LedgerEntryStatus.FAILED):
            raise LedgerInvariantError("cannot suspend a succeeded or failed ledger entry")
        aware = _require_aware("now", now)
        if aware is None:
            raise ValueError("now must be timezone-aware")
        prior = self.status.value
        self.status = LedgerEntryStatus.SUSPENDED
        self.updated_at = aware
        return prior

    def release_suspension(self, *, prior_status: str, now: datetime) -> None:
        """Restore the status from before the hang.

        The restored status is not success, failure, or another hang.
        """
        if self.status is not LedgerEntryStatus.SUSPENDED:
            raise LedgerInvariantError("ledger entry is not suspended")
        restored = LedgerEntryStatus(prior_status)
        if restored in (
            LedgerEntryStatus.SUCCEEDED,
            LedgerEntryStatus.FAILED,
            LedgerEntryStatus.SUSPENDED,
        ):
            raise LedgerInvariantError(
                "releasing a suspension cannot book success, failure, or another suspension"
            )
        aware = _require_aware("now", now)
        if aware is None:
            raise ValueError("now must be timezone-aware")
        self.status = restored
        self.updated_at = aware


def ensure_insertable(entry: LedgerEntry) -> None:
    """Reject an insert that is already succeeded.

    Receipt arrival inserts ``receipt_unfilled``. Settlement inserts
    ``awaiting_receipt``. Success is an update performed by backfill.
    """
    if entry.status is LedgerEntryStatus.SUCCEEDED:
        raise LedgerInvariantError(
            "cannot insert a succeeded ledger entry; receipt arrival is not success"
        )
