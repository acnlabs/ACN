"""On-chain confirmation checks against the chain node. No live RPC."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntryStatus,
    RecoveryTarget,
    recovery_intent_for,
)
from acn.services.ledger_reconciliation import OnChainAuthority
from acn.services.ledger_service import LedgerService
from acn.services.on_chain_receipt import (
    ExpectedOnChainTransfer,
    FakeOnChainNode,
    OnChainReceipt,
    OnChainReceiptRejected,
    OnChainReceiptUnchecked,
    OnChainUnconfirmed,
    validate_on_chain_receipt,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_TX = "0xfakehashok"
_RECIPIENT = "0xrecipienttest"


def _authority_receipt(**overrides: object) -> OnChainReceipt:
    values: dict[str, object] = {
        "tx_hash": _TX,
        "amount": "25.00",
        "asset": "usdc",
        "recipient": _RECIPIENT,
        "status": "confirmed",
    }
    values.update(overrides)
    return OnChainReceipt(**values)  # type: ignore[arg-type]


def _ledger_receipt(**overrides: object) -> ChannelReceipt:
    values: dict[str, object] = {
        "idempotency_key": "outbox-chain-1",
        "channel": LedgerChannel.ON_CHAIN,
        "direction": LedgerDirection.DEBIT,
        "amount": "25.00",
        "channel_succeeded": True,
        "channel_target_ref": _RECIPIENT,
        "billing_transaction_id": _TX,
        "amount_unit": "usdc",
        "payment_task_id": "pay-1",
        "task_id": "task-1",
    }
    values.update(overrides)
    return ChannelReceipt(**values)  # type: ignore[arg-type]


def test_matching_receipt_is_accepted_and_mismatch_is_not() -> None:
    expected = ExpectedOnChainTransfer(
        amount="25.00",
        asset="usdc",
        recipient=_RECIPIENT,
        tx_hash=_TX,
    )
    assert validate_on_chain_receipt(expected, _authority_receipt()).accepted is True
    assert (
        validate_on_chain_receipt(expected, _authority_receipt(amount="9.00")).reason
        == "amount_mismatch"
    )
    assert (
        validate_on_chain_receipt(
            expected, _authority_receipt(recipient="0xother")
        ).reason
        == "recipient_mismatch"
    )
    pending = validate_on_chain_receipt(
        expected, _authority_receipt(status="pending")
    )
    assert pending.pending is True
    assert pending.accepted is False
    assert pending.failed is False


@pytest.mark.asyncio
async def test_confirmed_transfer_parks_then_backfill_succeeds() -> None:
    authority = OnChainAuthority()
    recorded = await authority.record_transfer(
        amount="25.00",
        asset="usdc",
        recipient=_RECIPIENT,
        idempotency_key="outbox-chain-1",
        signer_id="agent-signer",
    )
    replay = await authority.record_transfer(
        amount="25.00",
        asset="usdc",
        recipient=_RECIPIENT,
        idempotency_key="outbox-chain-1",
        signer_id="agent-signer",
    )
    assert recorded.tx_hash == replay.tx_hash
    assert authority.transfer_count == 1

    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, on_chain_authority=authority)
    receipt = _ledger_receipt(billing_transaction_id=recorded.tx_hash)
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    assert parked.status is not LedgerEntryStatus.SUCCEEDED

    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED
    again = await service.note_receipt_arrived(receipt, now=_NOW)
    assert again.status is LedgerEntryStatus.SUCCEEDED
    assert repo.stored_count() == 1
    filled_again = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled_again.status is LedgerEntryStatus.SUCCEEDED
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_pending_stays_pending_and_is_not_failed() -> None:
    authority = FakeOnChainNode(default_status="pending")
    recorded = await authority.record_transfer(
        amount="25.00",
        asset="usdc",
        recipient=_RECIPIENT,
        idempotency_key="outbox-pending",
        signer_id="agent-signer",
    )
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, on_chain_authority=authority)
    receipt = _ledger_receipt(
        idempotency_key="outbox-pending",
        billing_transaction_id=recorded.tx_hash,
    )

    with pytest.raises(OnChainUnconfirmed):
        await service.note_receipt_arrived(receipt, now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-pending") is None

    authority.seed(
        OnChainReceipt(
            tx_hash=recorded.tx_hash,
            amount="25.00",
            asset="usdc",
            recipient=_RECIPIENT,
            status="confirmed",
        )
    )
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_mismatch_reverted_and_unknown_hash_do_not_succeed() -> None:
    authority = FakeOnChainNode()
    authority.seed(_authority_receipt(amount="9.00"))
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, on_chain_authority=authority)
    receipt = _ledger_receipt()

    with pytest.raises(OnChainReceiptRejected, match="amount_mismatch"):
        await service.note_receipt_arrived(receipt, now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-chain-1") is None

    authority.seed(_authority_receipt(recipient="0xother"))
    with pytest.raises(OnChainReceiptRejected, match="recipient_mismatch"):
        await service.note_receipt_arrived(receipt, now=_NOW)

    authority.seed(_authority_receipt())
    await service.note_receipt_arrived(receipt, now=_NOW)
    authority.seed(_authority_receipt(amount="9.00"))
    with pytest.raises(OnChainReceiptRejected, match="amount_mismatch"):
        await service.backfill_from_receipt(receipt, now=_NOW)
    stored = await repo.get_by_idempotency_key("outbox-chain-1")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.RECEIPT_UNFILLED
    assert stored.status is not LedgerEntryStatus.SUCCEEDED

    unknown = _ledger_receipt(
        idempotency_key="outbox-unknown",
        billing_transaction_id="0xunknown",
    )
    with pytest.raises(OnChainReceiptRejected, match="missing_receipt"):
        await service.note_receipt_arrived(unknown, now=_NOW)


@pytest.mark.asyncio
async def test_payload_success_bit_cannot_override_node() -> None:
    authority = FakeOnChainNode()
    authority.seed(_authority_receipt(status="reverted"))
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, on_chain_authority=authority)
    receipt = _ledger_receipt(channel_succeeded=True)

    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    filled = await service.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.FAILED
    assert filled.recovery_intent is None


@pytest.mark.asyncio
async def test_missing_authority_fails_closed_and_node_error_is_not_success() -> None:
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo)
    with pytest.raises(OnChainReceiptUnchecked):
        await service.note_receipt_arrived(_ledger_receipt(), now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-chain-1") is None

    authority = FakeOnChainNode()
    authority.seed(_authority_receipt())
    authority.fail_retrieve = True
    failing = LedgerService(repo, on_chain_authority=authority)
    with pytest.raises(RuntimeError, match="chain node unavailable"):
        await failing.note_receipt_arrived(_ledger_receipt(), now=_NOW)
    assert await repo.get_by_idempotency_key("outbox-chain-1") is None


@pytest.mark.asyncio
async def test_on_chain_recovery_stays_on_recipient_not_custody() -> None:
    authority = FakeOnChainNode()
    authority.seed(_authority_receipt())
    repo = InMemoryLedgerRepository()
    service = LedgerService(repo, on_chain_authority=authority)
    receipt = _ledger_receipt()
    parked = await service.note_receipt_arrived(receipt, now=_NOW)
    intent = recovery_intent_for(parked)
    assert intent.target is RecoveryTarget.ON_CHAIN
    assert intent.target_ref == _RECIPIENT
    assert intent.returns_to_custody is False
    assert intent.custody_account_id is None
