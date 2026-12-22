"""Item 11: charge placeholder, order identity, and status write order.

Same-key occupancy must not charge once per checkout session. A later
failure must not replace a confirmed status or the bound order identity.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.protocols.acp import AcpProtocol, AcpRejected
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.machine_payments import MachinePaymentRejected, MachinePaymentsProtocol
from acn.protocols.machine_payments.handshake import parse_payment_credential
from acn.protocols.ucp import UcpProtocol, UcpRejected
from acn.services.google_pay_receipt import (
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from acn.services.ledger_service import LedgerService
from acn.services.stripe_receipt import (
    FakeStripeAuthority,
    StripeReceiptRejected,
    UnavailableStripeAuthority,
)
from tests.protocols.test_acp import _checkout as _acp_checkout
from tests.protocols.test_machine_payments import (
    _challenge_header,
    _credential_header,
    _stripe_request,
)
from tests.protocols.test_ucp import _checkout as _ucp_checkout
from tests.protocols.test_ucp import _discovery, _order
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_AMOUNT = "25.00"
_CURRENCY = "usd"
_PAY = "gpay_pay_a"
_TOKEN = "gpay_tok_test"
_SPT = "spt_agent_token"


class _DecliningStripe(FakeStripeAuthority):
    async def charge_off_session(self, **kwargs: object) -> object:
        del kwargs
        raise StripeReceiptRejected("card_declined")


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed(
    manager: PaymentTaskManager,
    *,
    status: PaymentTaskStatus = PaymentTaskStatus.CREATED,
    currency: str = _CURRENCY,
) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="charge order",
        amount=_AMOUNT,
        currency=currency,
        status=status,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _acp(
    manager: PaymentTaskManager,
    stripe: FakeStripeAuthority | UnavailableStripeAuthority | None,
) -> tuple[AcpProtocol, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    protocol = AcpProtocol(
        ledger=LedgerService(repo, stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    return protocol, repo


def _ucp(
    manager: PaymentTaskManager,
    google_pay: FakeGooglePayChannel | None,
) -> tuple[UcpProtocol, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    protocol = UcpProtocol(
        ledger=LedgerService(repo, google_pay_authority=google_pay),
        payment_tasks=manager,
        google_pay=google_pay,
    )
    return protocol, repo


def _mpp_call(
    protocol: MachinePaymentsProtocol,
    task_id: str,
    *,
    challenge_id: str,
    idempotency_key: str,
) -> object:
    request = _stripe_request()
    return protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id=challenge_id,
                method="stripe",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id=challenge_id,
                method="stripe",
                request=request,
                payload={"spt": _SPT},
            )
        },
        payment_task_id=task_id,
        idempotency_key=idempotency_key,
        now=_NOW,
    )


@pytest.mark.asyncio
async def test_same_key_charges_once_and_rejects_a_different_session() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority()
    protocol, repo = _acp(manager, stripe)

    first = await protocol.settle(
        checkout_payload=_acp_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-same-key",
        human_confirmed=True,
        now=_NOW,
    )
    assert first.verdict == "accepted"
    assert first.ledger_entry is not None
    assert stripe.charge_count == 1

    with pytest.raises(AcpRejected, match="payment_identity_conflict"):
        await protocol.settle(
            checkout_payload=_acp_checkout(id="cs_other"),
            payment_task_id=task.task_id,
            idempotency_key="acp-same-key",
            human_confirmed=True,
            now=_NOW,
        )

    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.payment_id == first.ledger_entry.channel_target_ref
    assert first.ledger_entry.idempotency_key == "acp-same-key"
    assert stored.task_metadata.get("checkout_session_id") == "cs_acp_1"
    assert stripe.charge_count == 1
    assert repo.stored_count() == 1
    replay = await protocol.settle(
        checkout_payload=_acp_checkout(),
        payment_task_id=task.task_id,
        idempotency_key="acp-same-key",
        human_confirmed=True,
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert replay.ledger_entry is not None
    assert replay.ledger_entry.channel_target_ref == stored.payment_id
    assert replay.ledger_entry.idempotency_key == "acp-same-key"
    assert stripe.charge_count == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_sessions_charge_once() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority()
    protocol, repo = _acp(manager, stripe)

    async def _settle(session_id: str) -> str:
        try:
            result = await protocol.settle(
                checkout_payload=_acp_checkout(id=session_id),
                payment_task_id=task.task_id,
                idempotency_key="acp-concurrent",
                human_confirmed=True,
                now=_NOW,
            )
        except AcpRejected as exc:
            return str(exc)
        return result.verdict

    outcomes = await asyncio.gather(_settle("cs_acp_1"), _settle("cs_other"))
    assert outcomes.count("accepted") == 1
    assert "payment_identity_conflict" in outcomes
    assert stripe.charge_count == 1
    assert repo.stored_count() == 1
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    row = await repo.get_by_idempotency_key("acp-concurrent")
    assert row is not None
    assert row.idempotency_key == "acp-concurrent"
    assert stored.payment_id == row.channel_target_ref


@pytest.mark.asyncio
async def test_cancelled_payment_cannot_be_restarted() -> None:
    manager = await _manager()
    task = await _seed(manager, status=PaymentTaskStatus.CANCELLED)
    unavailable = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository()),
        payment_tasks=manager,
        stripe_authority=UnavailableStripeAuthority(),
    )
    with pytest.raises(MachinePaymentRejected, match="payment_cancelled"):
        await _mpp_call(
            unavailable,
            task.task_id,
            challenge_id="ch_cancelled",
            idempotency_key="mpp-cancelled",
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CANCELLED

    google_pay = FakeGooglePayChannel()
    protocol, repo = _ucp(manager, google_pay)
    with pytest.raises(UcpRejected, match="payment_cancelled"):
        await protocol.settle(
            checkout_payload=_ucp_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-cancelled-missing",
            payment_id=_PAY,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CANCELLED
    assert repo.stored_count() == 0

    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY,
            amount=_AMOUNT,
            currency=_CURRENCY,
            status=STATUS_SUCCEEDED,
            token=_TOKEN,
        )
    )
    with pytest.raises(UcpRejected, match="payment_cancelled"):
        await protocol.settle(
            checkout_payload=_ucp_checkout(status="completed"),
            payment_task_id=task.task_id,
            idempotency_key="ucp-cancelled-paid",
            payment_id=_PAY,
            human_completed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CANCELLED
    assert google_pay.retrieve_count == 0


@pytest.mark.asyncio
async def test_later_failure_cannot_overwrite_confirmed_status() -> None:
    manager = await _manager()
    task = await _seed(manager)
    stripe = FakeStripeAuthority()
    protocol = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    paid = await _mpp_call(
        protocol,
        task.task_id,
        challenge_id="ch_original",
        idempotency_key="mpp-confirmed",
    )
    assert paid.verdict == "accepted"

    stale = await manager.get_task(task.task_id)
    assert stale is not None
    stale.status = PaymentTaskStatus.PAYMENT_PENDING
    request = _stripe_request()
    challenges = protocol.parse_challenge(
        status_code=402,
        headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_late_failure",
                method="stripe",
                request=request,
            )
        },
    )
    credential = parse_payment_credential(
        headers={
            "Authorization": _credential_header(
                challenge_id="ch_late_failure",
                method="stripe",
                request=request,
                payload={"spt": _SPT},
            )
        },
        challenges=challenges,
    )
    await protocol._attach_event(
        stale,
        status=PaymentTaskStatus.PAYMENT_FAILED,
        challenge=challenges[0],
        credential=credential,
        verdict="failed",
    )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("challenge_id") == "ch_original"
    assert stored.task_metadata.get("rejected_challenge_id") == "ch_late_failure"

    await manager.update_task_status(task.task_id, PaymentTaskStatus.PAYMENT_PENDING)
    await manager.update_task_status(task.task_id, PaymentTaskStatus.PAYMENT_FAILED)
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED


@pytest.mark.asyncio
async def test_delayed_discovery_does_not_downgrade_confirmed_payment() -> None:
    manager = await _manager()
    task = await _seed(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY,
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
        idempotency_key="ucp-discovery-paid",
        payment_id=_PAY,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    original_get = manager.get_task
    seen = {"stale": False}

    async def _stale_once(task_id: str) -> PaymentTask | None:
        loaded = await original_get(task_id)
        if loaded is not None and not seen["stale"]:
            seen["stale"] = True
            loaded.status = PaymentTaskStatus.CREATED
        return loaded

    manager.get_task = _stale_once  # type: ignore[method-assign]
    discovered = await protocol.settle_discovery(
        discovery_payload=_discovery(),
        payment_task_id=task.task_id,
    )
    manager.get_task = original_get  # type: ignore[method-assign]
    assert discovered.verdict == "pending"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("product_ids") == ["prod_fasteners"]


@pytest.mark.asyncio
async def test_wrong_checkout_does_not_become_the_refund_identity() -> None:
    manager = await _manager()
    task = await _seed(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_PAY,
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
        payment_id=_PAY,
        human_completed=True,
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    mismatch = await protocol.settle(
        checkout_payload=_ucp_checkout(status="completed", id="chk_other"),
        payment_task_id=task.task_id,
        idempotency_key="ucp-wrong-checkout",
        payment_id=_PAY,
        human_completed=True,
        now=_NOW,
    )
    assert mismatch.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("checkout_id") == "chk_ucp_1"
    assert stored.task_metadata.get("rejected_checkout_id") == "chk_other"
    with pytest.raises(UcpRejected, match="checkout_mismatch"):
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
async def test_second_challenge_does_not_replace_the_first() -> None:
    manager = await _manager()
    task = await _seed(manager)
    declining = _DecliningStripe()
    first_protocol = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=declining),
        payment_tasks=manager,
        stripe_authority=declining,
    )
    with pytest.raises(MachinePaymentRejected):
        await _mpp_call(
            first_protocol,
            task.task_id,
            challenge_id="ch_original",
            idempotency_key="mpp-decline",
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.task_metadata.get("challenge_id") == "ch_original"

    stripe = FakeStripeAuthority()
    retry = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    with pytest.raises(MachinePaymentRejected, match="challenge_mismatch"):
        await _mpp_call(
            retry,
            task.task_id,
            challenge_id="ch_replaced",
            idempotency_key="mpp-other",
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.task_metadata.get("challenge_id") == "ch_original"
    assert stored.task_metadata.get("rejected_challenge_id") == "ch_replaced"
    assert stripe.charge_count == 0

    accepted = await _mpp_call(
        retry,
        task.task_id,
        challenge_id="ch_original",
        idempotency_key="mpp-retry",
    )
    assert accepted.verdict == "accepted"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("challenge_id") == "ch_original"
    assert stripe.charge_count == 1
