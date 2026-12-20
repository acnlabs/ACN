"""On-chain confirmation checks for the ACN ledger.

A payload arriving is not success. The chain node is asked for its own
record, and that record is accepted only when amount, asset, transaction
hash, recipient, and status ``confirmed`` or ``finalized`` match the
expected transfer. Pending stays pending.

This module does not call a chain node, does not hold coins, and does
not write a second ledger. Recovery stays on the contract or address
and does not return to the platform custody account.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Protocol
from uuid import uuid4

import structlog

from ..core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    normalize_amount,
)

logger = structlog.get_logger(__name__)

STATUS_CONFIRMED = "confirmed"
STATUS_FINALIZED = "finalized"
STATUS_PENDING = "pending"
STATUS_UNCONFIRMED = "unconfirmed"
STATUS_SUBMITTED = "submitted"
STATUS_FAILED = "failed"
STATUS_REVERTED = "reverted"

_CONFIRMED_STATUSES = frozenset({STATUS_CONFIRMED, STATUS_FINALIZED})
_PENDING_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_UNCONFIRMED, STATUS_SUBMITTED}
)
_FAILED_STATUSES = frozenset({STATUS_FAILED, STATUS_REVERTED})


class OnChainReceiptRejected(ValueError):
    """The on-chain record does not match the expected transfer."""


class OnChainReceiptUnchecked(RuntimeError):
    """An on-chain receipt was offered without a node authority to check it."""


class OnChainUnconfirmed(RuntimeError):
    """The transaction is still pending. Not success and not failure."""

    def __init__(self, receipt: OnChainReceipt) -> None:
        self.receipt = receipt
        super().__init__("On-chain transfer is not confirmed yet")


@dataclass(frozen=True, slots=True)
class OnChainReceipt:
    """One transaction snapshot from the chain-node authority."""

    tx_hash: str
    amount: str
    asset: str
    recipient: str
    status: str
    network: str = "unknown"
    transfer_index: str = "0"


@dataclass(frozen=True, slots=True)
class ExpectedOnChainTransfer:
    """The transfer a confirmation receipt must match before it can be accepted."""

    amount: str
    asset: str
    recipient: str
    tx_hash: str | None = None


@dataclass(frozen=True, slots=True)
class OnChainReceiptVerdict:
    """Outcome of one confirmation check. Pending is neither accepted nor failed."""

    accepted: bool
    pending: bool
    failed: bool
    reason: str
    receipt: OnChainReceipt | None = None


class OnChainNodeAuthority(Protocol):
    """Chain node as the amount authority. Tests inject a fake. No live I/O."""

    async def retrieve_receipt(self, tx_hash: str) -> OnChainReceipt | None:
        """Return the node's own record for a transaction hash."""
        ...


def validate_on_chain_receipt(
    expected: ExpectedOnChainTransfer,
    receipt: OnChainReceipt | None,
) -> OnChainReceiptVerdict:
    """Accept a receipt only when amount, asset, hash, recipient, and status match."""
    if receipt is None:
        return OnChainReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason="missing_receipt",
            receipt=None,
        )

    status = receipt.status.strip().lower()
    if status in _PENDING_STATUSES:
        return OnChainReceiptVerdict(
            accepted=False,
            pending=True,
            failed=False,
            reason=status,
            receipt=receipt,
        )

    mismatch = _mismatch_reason(expected, receipt)
    if mismatch is not None:
        return OnChainReceiptVerdict(
            accepted=False,
            pending=False,
            failed=False,
            reason=mismatch,
            receipt=receipt,
        )

    if status in _CONFIRMED_STATUSES:
        return OnChainReceiptVerdict(
            accepted=True,
            pending=False,
            failed=False,
            reason="matched",
            receipt=receipt,
        )

    failed = status in _FAILED_STATUSES or status not in _CONFIRMED_STATUSES
    return OnChainReceiptVerdict(
        accepted=False,
        pending=False,
        failed=failed,
        reason="status_not_confirmed",
        receipt=receipt,
    )


def expected_transfer_from_receipt(
    receipt: ChannelReceipt,
) -> ExpectedOnChainTransfer:
    """Read the expected on-chain transfer from a ledger receipt.

    ``channel_target_ref`` stays the recipient contract or address so
    Decision 13 recovery can point at that target. The transaction hash
    used for the node query is ``billing_transaction_id``.
    """
    asset = (receipt.amount_unit or "").strip() or "eth"
    return ExpectedOnChainTransfer(
        amount=normalize_amount(receipt.amount),
        asset=asset,
        recipient=(receipt.channel_target_ref or "").strip(),
        tx_hash=(receipt.billing_transaction_id or "").strip() or None,
    )


def receipt_with_authority_outcome(
    receipt: ChannelReceipt,
    verdict: OnChainReceiptVerdict,
) -> ChannelReceipt:
    """Copy the authority outcome onto the ledger receipt. Payload is ignored."""
    return replace(receipt, channel_succeeded=verdict.accepted)


def _mismatch_reason(
    expected: ExpectedOnChainTransfer, receipt: OnChainReceipt
) -> str | None:
    try:
        same_amount = Decimal(normalize_amount(expected.amount)) == Decimal(
            normalize_amount(receipt.amount)
        )
    except (InvalidOperation, ValueError):
        return "amount_unreadable"
    if not same_amount:
        return "amount_mismatch"
    if receipt.asset.strip().lower() != expected.asset.strip().lower():
        return "asset_mismatch"
    expected_hash = (expected.tx_hash or "").strip()
    if not expected_hash:
        return "missing_expected_id"
    if receipt.tx_hash.strip() != expected_hash:
        return "tx_hash_mismatch"
    expected_recipient = expected.recipient.strip()
    if not expected_recipient:
        return "missing_recipient"
    if receipt.recipient.strip().lower() != expected_recipient.lower():
        return "recipient_mismatch"
    return None


class UnavailableOnChainNode:
    """Fail-closed chain-node port used when no live authority is wired."""

    async def retrieve_receipt(self, tx_hash: str) -> OnChainReceipt | None:
        del tx_hash
        return None


class FakeOnChainNode:
    """In-memory chain-node receipts. Does not call a live RPC."""

    def __init__(self, *, default_status: str = STATUS_CONFIRMED) -> None:
        self.default_status = default_status
        self.receipts: dict[str, OnChainReceipt] = {}
        self._transfers_by_key: dict[str, OnChainReceipt] = {}
        self.transfer_count = 0
        self.fail_retrieve = False

    def seed(self, receipt: OnChainReceipt) -> None:
        self.receipts[receipt.tx_hash.strip()] = receipt

    async def retrieve_receipt(self, tx_hash: str) -> OnChainReceipt | None:
        if self.fail_retrieve:
            raise RuntimeError("chain node unavailable")
        return self.receipts.get(tx_hash.strip())

    async def record_transfer(
        self,
        *,
        amount: str,
        asset: str,
        recipient: str,
        idempotency_key: str,
        signer_id: str,
    ) -> OnChainReceipt:
        """Record a fake broadcast. ACN does not hold coins or sign here."""
        key = idempotency_key.strip()
        if not key:
            raise ValueError("idempotency_key cannot be empty")
        existing = self._transfers_by_key.get(key)
        if existing is not None:
            logger.info("on_chain_transfer_idempotent_replay", idempotency_key=key)
            return existing
        signer = signer_id.strip()
        if not signer:
            raise OnChainReceiptRejected("on-chain transfer needs a signer id")
        normalized = normalize_amount(amount)
        if Decimal(normalized) <= 0:
            raise ValueError("On-chain amount must be positive")
        target = recipient.strip()
        if not target:
            raise OnChainReceiptRejected("on-chain transfer needs a recipient")

        self.transfer_count += 1
        tx_hash = f"0xfake{uuid4().hex}"
        receipt = OnChainReceipt(
            tx_hash=tx_hash,
            amount=normalized,
            asset=asset.strip().lower(),
            recipient=target,
            status=self.default_status,
        )
        self._transfers_by_key[key] = receipt
        self.seed(receipt)
        logger.info(
            "on_chain_transfer_recorded",
            idempotency_key=key,
            tx_hash=tx_hash,
            status=receipt.status,
            amount=normalized,
            asset=receipt.asset,
            signer_id=signer,
        )
        return receipt


def channel_receipt_from_on_chain(
    *,
    idempotency_key: str,
    on_chain_receipt: OnChainReceipt,
    direction: LedgerDirection = LedgerDirection.DEBIT,
    payment_task_id: str | None = None,
    task_id: str | None = None,
) -> ChannelReceipt:
    """Build a ledger receipt from a node snapshot. Not yet success."""
    status = on_chain_receipt.status.strip().lower()
    return ChannelReceipt(
        idempotency_key=idempotency_key,
        channel=LedgerChannel.ON_CHAIN,
        direction=direction,
        amount=on_chain_receipt.amount,
        channel_succeeded=status in _CONFIRMED_STATUSES,
        payment_task_id=payment_task_id,
        task_id=task_id,
        channel_target_ref=on_chain_receipt.recipient,
        billing_transaction_id=on_chain_receipt.tx_hash,
        amount_unit=on_chain_receipt.asset,
        network=on_chain_receipt.network,
        transfer_index=on_chain_receipt.transfer_index,
    )
