"""ACT 2.0 token parse and wallet-layer acceptance.

No live Alipay calls. AP2 PaymentTask is the event source. Debit stays
on the fake Alipay channel. ACN does not open a fund pool.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import LedgerChannel, LedgerEntryStatus
from acn.protocols.act2 import (
    PROTOCOL_DISPLAY_NAME,
    Act2Protocol,
    Act2Rejected,
    parse_payment_token,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.alipay_receipt import (
    STATUS_TRADE_CLOSED,
    STATUS_TRADE_SUCCESS,
    STATUS_WAIT_BUYER_PAY,
    FakeAlipayChannel,
)
from acn.services.ledger_service import LedgerService
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "CNY"


def _l2_token(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "delegation_id": "dlg_l2_ok",
        "delegation_mode": "SPECIFIED",
        "authorization_level": "L2",
        "max_total_amount": "100.00",
        "times_limit": "3",
        "validity_start_time": "2026-12-01T00:00:00Z",
        "validity_end_time": "2026-12-31T23:59:59Z",
        "currency": "CNY",
        "status": "Active",
        "agreement_no": "agr_fake_1",
        "agent_id": "buyer-1",
        "ext": {"commerce": {"max_single_amount": "50.00"}},
    }
    payload.update(overrides)
    return payload


def _l3_token(**overrides: object) -> dict[str, object]:
    payload = _l2_token(
        delegation_id="dlg_l3_ok",
        delegation_mode="BOUNDED",
        authorization_level="L3",
    )
    payload.update(overrides)
    return payload


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed_task(manager: PaymentTaskManager) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="act 2.0 payment",
        amount=_AMOUNT,
        currency=_CURRENCY,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _protocol(
    *,
    alipay: FakeAlipayChannel | None,
    manager: PaymentTaskManager,
) -> tuple[Act2Protocol, LedgerService, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, alipay_authority=alipay)
    protocol = Act2Protocol(ledger=ledger, payment_tasks=manager, alipay=alipay)
    return protocol, ledger, repo


def test_token_parse_succeeds_and_raw_account_is_rejected() -> None:
    parsed = parse_payment_token(_l2_token())
    assert parsed.delegation_id == "dlg_l2_ok"
    assert parsed.authorization_level == "L2"
    assert parsed.max_total_amount == "100.00"
    assert parsed.times_limit == 3
    assert parsed.agreement_no == "agr_fake_1"
    assert parsed.instrument_bound is True

    with pytest.raises(Act2Rejected, match="raw_account_material"):
        parse_payment_token(_l2_token(account_no="2088123456789012"))
    with pytest.raises(Act2Rejected, match="raw_account_material"):
        parse_payment_token(_l2_token(card_number="4111111111111111"))
    with pytest.raises(Act2Rejected, match="raw_account_material"):
        parse_payment_token(_l2_token(alipay_logon_id="user@example.com"))
    with pytest.raises(Act2Rejected, match="raw_account_material"):
        parse_payment_token(_l2_token(pay_password="secret"))
    with pytest.raises(Act2Rejected, match="unknown_authorization_level"):
        parse_payment_token(_l2_token(authorization_level="L9"))


@pytest.mark.asyncio
async def test_l2_valid_grant_accepted_after_park_and_backfill() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)

    parsed_only = protocol.parse(_l2_token())
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED
    assert parsed_only.authorization_level == "L2"

    result = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-l2-1",
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.settlement_destination == "alipay"
    assert result.channel is LedgerChannel.ALIPAY
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert result.payment_task is not None
    assert result.payment_task.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert result.payment_task.task_metadata["protocol"] == PROTOCOL_DISPLAY_NAME
    replay = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-l2-1",
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert alipay.charge_count == 1
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_l3_valid_grant_accepted_after_park_and_backfill() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    result = await protocol.settle(
        token_payload=_l3_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-l3-1",
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert repo.stored_count() == 1
    assert alipay.charge_count == 1


@pytest.mark.asyncio
async def test_l1_or_no_grant_is_not_unattended_success() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)

    l1 = await protocol.settle(
        token_payload={
            "authorization_level": "L1",
            "payment_proof": "proof_l1",
            "currency": "CNY",
        },
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-l1-1",
        now=_NOW,
    )
    assert l1.verdict == "pending"
    assert l1.verdict != "accepted"
    assert l1.reason == "user_confirmation_required"
    assert l1.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert alipay.charge_count == 0
    assert repo.stored_count() == 0

    missing = await protocol.settle(
        token_payload={"currency": "CNY", "payment_proof": "proof_none"},
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-nogrant-1",
        now=_NOW,
    )
    assert missing.verdict != "accepted"
    assert missing.ledger_entry is None
    assert alipay.charge_count == 0


@pytest.mark.asyncio
async def test_expired_grant_or_over_limit_rejected_ledger_not_succeeded() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)

    expired = await protocol.settle(
        token_payload=_l2_token(validity_end_time="2026-12-01T00:00:00Z"),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-expired-1",
        now=_NOW,
    )
    assert expired.verdict == "failed"
    assert expired.reason == "grant_expired"
    assert expired.ledger_entry is None
    assert await repo.get_by_idempotency_key("act2-expired-1") is None

    over_amount = await protocol.settle(
        token_payload=_l2_token(max_total_amount="10.00"),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-over-amt-1",
        now=_NOW,
    )
    assert over_amount.verdict == "failed"
    assert over_amount.reason == "amount_over_limit"
    assert over_amount.ledger_entry is None

    over_count = await protocol.settle(
        token_payload=_l2_token(times_limit="0"),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-over-cnt-1",
        now=_NOW,
        used_count=0,
    )
    assert over_count.verdict == "failed"
    assert over_count.reason == "count_over_limit"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert alipay.charge_count == 0
    assert repo.stored_count() == 0


@pytest.mark.asyncio
async def test_user_confirmation_still_required_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel(default_status=STATUS_WAIT_BUYER_PAY)
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    result = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-confirm-1",
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.reason == "user_confirmation_required"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert await repo.get_by_idempotency_key("act2-confirm-1") is None


@pytest.mark.asyncio
async def test_first_bind_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    token = _l2_token()
    del token["agreement_no"]
    result = await protocol.settle(
        token_payload=token,
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-bind-1",
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.reason == "first_bind_required"
    assert result.ledger_entry is None
    assert alipay.charge_count == 0
    assert repo.stored_count() == 0


@pytest.mark.asyncio
async def test_receipt_amount_or_id_mismatch_rejected() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    alipay.retrieve_amount_override = "9.00"
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    amount_mismatch = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-amt-mismatch",
        now=_NOW,
    )
    assert amount_mismatch.verdict == "failed"
    assert amount_mismatch.reason == "amount_mismatch"
    assert amount_mismatch.ledger_entry is None
    parked = await repo.get_by_idempotency_key("act2-amt-mismatch")
    assert parked is None or parked.status is not LedgerEntryStatus.SUCCEEDED

    alipay_id = FakeAlipayChannel()
    alipay_id.retrieve_trade_no_override = "2026othertrade"
    protocol_id, _ledger_id, repo_id = _protocol(alipay=alipay_id, manager=manager)
    id_mismatch = await protocol_id.settle(
        token_payload=_l2_token(delegation_id="dlg_l2_id"),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-id-mismatch",
        now=_NOW,
    )
    assert id_mismatch.verdict == "failed"
    assert id_mismatch.reason == "trade_no_mismatch"
    parked_id = await repo_id.get_by_idempotency_key("act2-id-mismatch")
    assert parked_id is None or parked_id.status is not LedgerEntryStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_payload_success_flag_cannot_override_alipay_authority() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel(default_status=STATUS_TRADE_CLOSED)
    protocol, _ledger, _repo = _protocol(alipay=alipay, manager=manager)
    result = await protocol.settle(
        token_payload=_l2_token(success=True, status="Active"),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-claim-1",
        claimed_success=True,
        now=_NOW,
    )
    assert result.verdict == "failed"
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.FAILED
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_FAILED
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert alipay.charge_count == 1
    assert STATUS_TRADE_SUCCESS != STATUS_TRADE_CLOSED


@pytest.mark.asyncio
async def test_caller_amount_must_match_the_payment_task() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel()
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    result = await protocol.settle(
        token_payload=_l2_token(),
        amount="1.00",
        currency="EUR",
        payment_task_id=task.task_id,
        idempotency_key="act2-eur-1",
        now=_NOW,
    )
    assert result.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert alipay.charge_count == 0
    assert await repo.get_by_idempotency_key("act2-eur-1") is None


@pytest.mark.asyncio
async def test_failed_retry_replays_terminal_result_without_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    alipay = FakeAlipayChannel(default_status=STATUS_TRADE_CLOSED)
    protocol, _ledger, repo = _protocol(alipay=alipay, manager=manager)
    first = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-fail-retry",
        now=_NOW,
    )
    assert first.verdict == "failed"
    await manager.update_task_status(task.task_id, PaymentTaskStatus.PAYMENT_FAILED)
    replay = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency=_CURRENCY,
        payment_task_id=task.task_id,
        idempotency_key="act2-fail-retry",
        now=_NOW,
    )
    assert replay.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_FAILED
    assert stored.status is not PaymentTaskStatus.PAYMENT_PENDING
    assert alipay.charge_count == 1
    row = await repo.get_by_idempotency_key("act2-fail-retry")
    assert row is not None
    assert row.status is LedgerEntryStatus.FAILED
