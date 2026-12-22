"""P1 payment review: concurrent amounts, receipt reuse, status, retry."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.protocols.acp import AcpProtocol, AcpRejected
from acn.protocols.act2 import Act2Protocol, Act2Rejected
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.machine_payments import MachinePaymentRejected, MachinePaymentsProtocol
from acn.protocols.ucp import UcpProtocol, UcpRejected
from acn.services.act2_grant_service import Act2GrantService
from acn.services.alipay_receipt import FakeAlipayChannel
from acn.services.google_pay_receipt import (
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from acn.services.ledger_service import LedgerService
from acn.services.stripe_receipt import FakeStripeAuthority, StripeReceipt
from tests.protocols.test_acp import _checkout as _acp_checkout
from tests.protocols.test_act2 import _l2_token, _signed_grant
from tests.protocols.test_machine_payments import (
    _challenge_header,
    _credential_header,
    _stripe_request,
)
from tests.protocols.test_ucp import _checkout as _ucp_checkout
from tests.protocols.test_ucp import _order
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_PAY_A = "gpay_pay_a"
_PAY_B = "gpay_pay_b"
_TOKEN = "gpay_tok_test"
_SPT = "spt_agent_token"
_GRANT_SECRET = "act2-grant-test-secret-must-be-32ch"


class _BarrierGooglePay(FakeGooglePayChannel):
    def __init__(self, parties: int) -> None:
        super().__init__()
        self._barrier = asyncio.Barrier(parties)

    async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
        await self._barrier.wait()
        return await super().retrieve_receipt(payment_id)

    async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
        await self._barrier.wait()
        return await super().retrieve_refund(refund_id)


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed_pay_task(
    manager: PaymentTaskManager,
    *,
    amount: str = _AMOUNT,
    currency: str = _CURRENCY,
    status: PaymentTaskStatus = PaymentTaskStatus.CREATED,
) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="p1 payment",
        amount=amount,
        currency=currency,
        status=status,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _ucp(
    manager: PaymentTaskManager,
    google_pay: FakeGooglePayChannel,
    repo: InMemoryLedgerRepository | None = None,
) -> tuple[UcpProtocol, InMemoryLedgerRepository]:
    stored = repo or InMemoryLedgerRepository()
    ledger = LedgerService(stored, google_pay_authority=google_pay)
    return (
        UcpProtocol(ledger=ledger, payment_tasks=manager, google_pay=google_pay),
        stored,
    )


@pytest.mark.asyncio
async def test_concurrent_ucp_payments_cannot_exceed_order_amount() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_A,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_B,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, repo = _ucp(manager, google_pay)

    async def _pay(key: str, pay_id: str) -> str:
        try:
            result = await protocol.settle(
                checkout_payload=_ucp_checkout(status="completed"),
                payment_task_id=task.task_id,
                idempotency_key=key,
                payment_id=pay_id,
                human_completed=True,
                now=_NOW,
            )
            return result.verdict
        except UcpRejected as exc:
            return str(exc)

    outcomes = await asyncio.gather(
        _pay("ucp-conc-a", _PAY_A),
        _pay("ucp-conc-b", _PAY_B),
    )
    accepted = [item for item in outcomes if item == "accepted"]
    succeeded = [
        row
        for row in (
            await repo.get_by_idempotency_key("ucp-conc-a"),
            await repo.get_by_idempotency_key("ucp-conc-b"),
        )
        if row is not None and row.status is LedgerEntryStatus.SUCCEEDED
    ]
    assert len(accepted) == 1
    assert len(succeeded) == 1
    assert sum(float(row.amount) for row in succeeded) == 25.0


@pytest.mark.asyncio
async def test_concurrent_ucp_refunds_cannot_exceed_paid_amount() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_A,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, repo = _ucp(manager, google_pay)
    paid = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-paid-refund-base",
        payment_id=_PAY_A,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"

    barrier_pay = FakeGooglePayChannel()
    barrier_pay.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_a",
            amount="20.00",
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    barrier_pay.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_b",
            amount="20.00",
            currency=_CURRENCY,
            status="refund_completed",
        )
    )
    protocol, repo = _ucp(manager, barrier_pay, repo)

    def _refund_order(adjustment_id: str) -> dict[str, object]:
        return _order(
            adjustments=[
                {
                    "id": adjustment_id,
                    "type": "refund",
                    "occurred_at": "2026-12-19T12:00:00Z",
                    "status": "completed",
                    "totals": [{"type": "total", "amount": -2000}],
                }
            ]
        )

    async def _refund(key: str, refund_id: str, adjustment_id: str) -> str:
        try:
            result = await protocol.settle_after_sales(
                order_payload=_refund_order(adjustment_id),
                payment_task_id=task.task_id,
                idempotency_key=key,
                refund_id=refund_id,
                now=_NOW,
            )
            return result.verdict
        except UcpRejected as exc:
            return str(exc)

    outcomes = await asyncio.gather(
        _refund("ucp-ref-a", "gpay_refund_a", "adj_a"),
        _refund("ucp-ref-b", "gpay_refund_b", "adj_b"),
    )
    credits = [
        row
        for row in (
            await repo.get_by_idempotency_key("ucp-ref-a"),
            await repo.get_by_idempotency_key("ucp-ref-b"),
        )
        if row is not None
        and row.direction is LedgerDirection.CREDIT
        and row.status is LedgerEntryStatus.SUCCEEDED
    ]
    assert sum(float(row.amount) for row in credits) <= 25.0
    assert "accepted" in outcomes


@pytest.mark.asyncio
async def test_same_stripe_receipt_cannot_confirm_two_orders() -> None:
    manager = await _manager()
    first = await _seed_pay_task(manager)
    second = await _seed_pay_task(manager)
    stripe = FakeStripeAuthority()
    stripe.seed(
        StripeReceipt(
            payment_intent_id="pi_shared",
            charge_id="ch_shared",
            amount=_AMOUNT,
            currency=_CURRENCY,
            status="succeeded",
        )
    )
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, stripe_authority=stripe)
    protocol = AcpProtocol(
        ledger=ledger, payment_tasks=manager, stripe_authority=stripe
    )
    accepted = await protocol.settle(
        checkout_payload=_acp_checkout(status="completed"),
        payment_task_id=first.task_id,
        idempotency_key="acp-shared-a",
        human_confirmed=True,
        payment_intent_id="pi_shared",
        now=_NOW,
    )
    assert accepted.verdict == "accepted"
    with pytest.raises((AcpRejected, Exception)):
        replay = await protocol.settle(
            checkout_payload=_acp_checkout(status="completed", id="cs_acp_2"),
            payment_task_id=second.task_id,
            idempotency_key="acp-shared-b",
            human_confirmed=True,
            payment_intent_id="pi_shared",
            now=_NOW,
        )
        assert replay.verdict != "accepted"
    stored_second = await repo.get_by_idempotency_key("acp-shared-b")
    assert stored_second is None or stored_second.status is not LedgerEntryStatus.SUCCEEDED
    first_row = await repo.get_by_idempotency_key("acp-shared-a")
    assert first_row is not None
    assert first_row.channel_event_id == "stripe:pi_shared"


@pytest.mark.asyncio
async def test_acp_same_key_rejects_a_different_checkout_session() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    stripe = FakeStripeAuthority()
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, stripe_authority=stripe)
    protocol = AcpProtocol(
        ledger=ledger, payment_tasks=manager, stripe_authority=stripe
    )
    first = await protocol.settle(
        checkout_payload=_acp_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-same-key",
        human_confirmed=True,
        now=_NOW,
    )
    assert first.verdict == "accepted"
    assert stripe.charge_count == 1
    with pytest.raises(AcpRejected):
        await protocol.settle(
            checkout_payload=_acp_checkout(id="cs_other"),
            payment_task_id=task.task_id,
            idempotency_key="acp-same-key",
            human_confirmed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.payment_id == first.payment_task.payment_id
    assert stripe.charge_count == 1
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_cancelled_payment_cannot_restart() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager, status=PaymentTaskStatus.CANCELLED)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_A,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, _repo = _ucp(manager, google_pay)
    with pytest.raises(UcpRejected):
        await protocol.settle(
            checkout_payload=_ucp_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-cancelled",
            payment_id=_PAY_A,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CANCELLED

    stripe = FakeStripeAuthority()
    mpp = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    request = _stripe_request()
    with pytest.raises(MachinePaymentRejected):
        await mpp.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_cancelled",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_cancelled",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-cancelled",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CANCELLED
    assert stripe.charge_count == 0


@pytest.mark.asyncio
async def test_wrong_ucp_checkout_does_not_replace_bound_identity() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_A,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, _repo = _ucp(manager, google_pay)
    paid = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-bound",
        payment_id=_PAY_A,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    mismatch = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed", id="chk_other"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-wrong-checkout",
        payment_id=_PAY_A,
        human_completed=True,
        now=_NOW,
    )
    assert mismatch.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.task_metadata.get("checkout_id") == "chk_ucp_1"
    with pytest.raises(UcpRejected):
        await protocol.settle_after_sales(
            order_payload=_order(
                checkout_id="chk_other",
                adjustments=[
                    {
                        "id": "adj_wrong",
                        "type": "refund",
                        "occurred_at": "2026-12-19T12:00:00Z",
                        "status": "completed",
                        "totals": [{"type": "total", "amount": -2500}],
                    }
                ],
            ),
            payment_task_id=task.task_id,
            idempotency_key="ucp-wrong-refund",
            refund_id="gpay_refund_wrong",
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_mpp_does_not_replace_original_challenge() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    stripe = FakeStripeAuthority()
    protocol = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    request = _stripe_request()
    first = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_original",
                method="stripe",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_original",
                method="stripe",
                request=request,
                payload={"spt": _SPT},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-original",
        now=_NOW,
    )
    assert first.verdict == "accepted"
    with pytest.raises(MachinePaymentRejected):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_replaced",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_replaced",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-replaced",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.task_metadata.get("challenge_id") == "ch_original"
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED


@pytest.mark.asyncio
async def test_mpp_and_act_reject_ucp_refund_as_payment() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    repo = InMemoryLedgerRepository()
    refund_row = LedgerEntry(
        idempotency_key="shared-refund-key",
        channel=LedgerChannel.GOOGLE_PAY,
        direction=LedgerDirection.CREDIT,
        amount=_AMOUNT,
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=task.task_id,
        billing_transaction_id="gpay_refund_shared",
    )
    await repo.insert(refund_row)
    refund_row.status = LedgerEntryStatus.SUCCEEDED
    await repo.save(refund_row)
    stripe = FakeStripeAuthority()
    mpp = MachinePaymentsProtocol(
        ledger=LedgerService(repo, stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    request = _stripe_request()
    with pytest.raises(MachinePaymentRejected, match="refund_entry_is_not_payment"):
        await mpp.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_refund_reuse",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_refund_reuse",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="shared-refund-key",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED

    cny_task = await _seed_pay_task(manager, currency="CNY")
    act_refund = LedgerEntry(
        idempotency_key="shared-refund-act",
        channel=LedgerChannel.GOOGLE_PAY,
        direction=LedgerDirection.CREDIT,
        amount=_AMOUNT,
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=cny_task.task_id,
    )
    await repo.insert(act_refund)
    act_refund.status = LedgerEntryStatus.SUCCEEDED
    await repo.save(act_refund)
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret=_GRANT_SECRET,
    )
    grant_id = await _signed_grant(grants)
    act = Act2Protocol(
        ledger=LedgerService(repo, alipay_authority=FakeAlipayChannel()),
        payment_tasks=manager,
        alipay=FakeAlipayChannel(),
        grants=grants,
    )
    with pytest.raises(Act2Rejected, match="refund_entry_is_not_payment"):
        await act.settle(
            token_payload=_l2_token(),
            amount=_AMOUNT,
            currency="CNY",
            payment_task_id=cny_task.task_id,
            idempotency_key="shared-refund-act",
            unattended_grant_id=grant_id,
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_act_retry_does_not_rewind_released_or_recount_usage() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager, currency="CNY")
    alipay = FakeAlipayChannel()
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret=_GRANT_SECRET,
    )
    grant_id = await _signed_grant(grants)
    repo = InMemoryLedgerRepository()
    protocol = Act2Protocol(
        ledger=LedgerService(repo, alipay_authority=alipay),
        payment_tasks=manager,
        alipay=alipay,
        grants=grants,
    )
    paid = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency="CNY",
        payment_task_id=task.task_id,
        idempotency_key="act-paid",
        unattended_grant_id=grant_id,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    spent, count = await grants.delegation_usage("dlg_l2_ok")
    released = await manager.get_task(task.task_id)
    assert released is not None
    released.status = PaymentTaskStatus.PAYMENT_RELEASED
    await manager.redis.set(
        f"{manager._prefix}{task.task_id}", released.model_dump_json()
    )
    replay = await protocol.settle(
        token_payload=_l2_token(),
        amount=_AMOUNT,
        currency="CNY",
        payment_task_id=task.task_id,
        idempotency_key="act-paid",
        unattended_grant_id=grant_id,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_RELEASED
    spent_after, count_after = await grants.delegation_usage("dlg_l2_ok")
    assert (spent_after, count_after) == (spent, count)
    with pytest.raises(Act2Rejected, match="delegation_mismatch"):
        await protocol.settle(
            token_payload=_l2_token(delegation_id="dlg_other"),
            amount=_AMOUNT,
            currency="CNY",
            payment_task_id=task.task_id,
            idempotency_key="act-paid",
            unattended_grant_id=grant_id,
            now=_NOW,
        )
    other_spent, other_count = await grants.delegation_usage("dlg_other")
    assert other_count == 0
    assert other_spent in {"0", "0.00"}


@pytest.mark.asyncio
async def test_ucp_retry_repairs_task_after_ledger_success() -> None:
    manager = await _manager()
    task = await _seed_pay_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY_A,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    protocol, repo = _ucp(manager, google_pay)
    paid = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-repair",
        payment_id=_PAY_A,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    broken = await manager.get_task(task.task_id)
    assert broken is not None
    broken.status = PaymentTaskStatus.PAYMENT_PENDING
    broken.payment_id = None
    await manager.redis.set(
        f"{manager._prefix}{task.task_id}", broken.model_dump_json()
    )
    repaired = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-repair",
        payment_id=_PAY_A,
        human_completed=True,
        now=_NOW,
    )
    assert repaired.verdict == "accepted"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    row = await repo.get_by_idempotency_key("ucp-repair")
    assert row is not None
    assert row.status is LedgerEntryStatus.SUCCEEDED
