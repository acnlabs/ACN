"""Focused regressions for remaining payment review gaps F1-F5 and F7-F9."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntryStatus,
    channel_event_id_for,
)
from acn.protocols.acp import AcpProtocol, AcpRejected
from acn.protocols.act2 import Act2Protocol, Act2Rejected
from acn.protocols.ap2.core import (
    PaymentTask,
    PaymentTaskManager,
    PaymentTaskStatus,
    SupportedNetwork,
)
from acn.protocols.machine_payments import MachinePaymentRejected, MachinePaymentsProtocol
from acn.protocols.ucp import UcpProtocol
from acn.services.act2_grant_service import Act2GrantRejected, Act2GrantService
from acn.services.alipay_receipt import FakeAlipayChannel
from acn.services.google_pay_receipt import (
    STATUS_REFUND_COMPLETED,
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
    GooglePayReceiptRejected,
    channel_receipt_from_google_pay,
)
from acn.services.ledger_service import LedgerService
from acn.services.on_chain_receipt import (
    FakeOnChainNode,
    OnChainReceipt,
    channel_receipt_from_on_chain,
)
from acn.services.payment_order_binding import OrderBindingRejected, bind_to_payment_task
from acn.services.stripe_receipt import (
    FakeStripeAuthority,
    StripeReceipt,
    UnavailableStripeAuthority,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_OWNER = "auth0|alipay-owner"
_GRANT_SECRET = "act2-grant-test-secret-must-be-32ch"


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


def _ucp_discovery() -> dict[str, object]:
    return {
        "query": "fasteners",
        "products": [{"id": "prod_fasteners", "variants": [{"id": "var_fasteners"}]}],
    }


def _acp_checkout(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "cs_acp_1",
        "status": "completed",
        "currency": "usd",
        "totals": [{"type": "total", "amount": 2500, "display_text": "Total"}],
        "fulfillment_address": {
            "name": "Ada Lovelace",
            "line_one": "123 Market St",
            "city": "San Francisco",
            "state": "CA",
            "country": "US",
            "postal_code": "94103",
        },
        "payment_data": {"token": "spt_acp_test_token", "provider": "stripe"},
    }
    payload.update(overrides)
    return payload


def _l2_token() -> dict[str, object]:
    return {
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


@pytest.mark.asyncio
async def test_f1_discovery_does_not_downgrade_confirmed_payment() -> None:
    manager = await _manager()
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="paid",
        amount="25.00",
        currency="usd",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    protocol = UcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository()),
        payment_tasks=manager,
        google_pay=FakeGooglePayChannel(),
    )
    result = await protocol.settle_discovery(
        discovery_payload=_ucp_discovery(),
        payment_task_id=task.task_id,
    )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert result.payment_task is not None
    assert result.payment_task.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.task_metadata.get("product_ids") == ["prod_fasteners"]


@pytest.mark.asyncio
async def test_f2_sign_cannot_overwrite_a_concurrent_revoke() -> None:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    grants = Act2GrantService(redis, signing_secret=_GRANT_SECRET)
    pending = await grants.create_pending(
        agent_id="buyer-1",
        merchant_id="seller-1",
        max_amount="100.00",
        currency="CNY",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        created_by="internal",
        now=_NOW,
    )
    await grants.revoke(pending.grant_id, revoked_by=_OWNER, now=_NOW)
    with pytest.raises(Act2GrantRejected, match="grant_revoked"):
        await grants.sign(
            pending.grant_id,
            owner_sub=_OWNER,
            agent_owner=_OWNER,
            now=_NOW,
        )
    stored = await grants.get(pending.grant_id)
    assert stored is not None
    assert stored.status == "revoked"


@pytest.mark.asyncio
async def test_f3_terminal_retry_records_usage_and_confirms_task() -> None:
    manager = await _manager()
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="act",
        amount="25.00",
        currency="CNY",
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret=_GRANT_SECRET,
    )
    pending = await grants.create_pending(
        agent_id="buyer-1",
        merchant_id="seller-1",
        max_amount="100.00",
        currency="CNY",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        created_by="internal",
        now=_NOW,
    )
    signed = await grants.sign(
        pending.grant_id, owner_sub=_OWNER, agent_owner=_OWNER, now=_NOW
    )
    alipay = FakeAlipayChannel()
    repo = InMemoryLedgerRepository()
    protocol = Act2Protocol(
        ledger=LedgerService(repo, alipay_authority=alipay),
        payment_tasks=manager,
        alipay=alipay,
        grants=grants,
    )
    original = grants.record_delegation_usage

    async def _boom(*args, **kwargs):
        raise RuntimeError("usage store down")

    grants.record_delegation_usage = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="usage store down"):
        await protocol.settle(
            token_payload=_l2_token(),
            amount="25.00",
            currency="CNY",
            payment_task_id=task.task_id,
            idempotency_key="act2-f3",
            unattended_grant_id=signed.grant_id,
            now=_NOW,
        )
    grants.record_delegation_usage = original  # type: ignore[method-assign]
    retry = await protocol.settle(
        token_payload=_l2_token(),
        amount="25.00",
        currency="CNY",
        payment_task_id=task.task_id,
        idempotency_key="act2-f3",
        unattended_grant_id=signed.grant_id,
        now=_NOW,
    )
    spent, count = await grants.delegation_usage("dlg_l2_ok")
    stored = await manager.get_task(task.task_id)
    assert retry.verdict == "accepted"
    assert spent == "25.00"
    assert count == 1
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    again = await protocol.settle(
        token_payload=_l2_token(),
        amount="25.00",
        currency="CNY",
        payment_task_id=task.task_id,
        idempotency_key="act2-f3",
        unattended_grant_id=signed.grant_id,
        now=_NOW,
    )
    spent2, count2 = await grants.delegation_usage("dlg_l2_ok")
    assert again.verdict == "accepted"
    assert spent2 == "25.00"
    assert count2 == 1


@pytest.mark.asyncio
async def test_f4_second_key_cannot_charge_an_already_paid_task() -> None:
    manager = await _manager()
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="act",
        amount="25.00",
        currency="CNY",
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret=_GRANT_SECRET,
    )
    pending = await grants.create_pending(
        agent_id="buyer-1",
        merchant_id="seller-1",
        max_amount="100.00",
        currency="CNY",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        created_by="internal",
        now=_NOW,
    )
    signed = await grants.sign(
        pending.grant_id, owner_sub=_OWNER, agent_owner=_OWNER, now=_NOW
    )
    alipay = FakeAlipayChannel()
    protocol = Act2Protocol(
        ledger=LedgerService(InMemoryLedgerRepository(), alipay_authority=alipay),
        payment_tasks=manager,
        alipay=alipay,
        grants=grants,
    )
    first = await protocol.settle(
        token_payload=_l2_token(),
        amount="25.00",
        currency="CNY",
        payment_task_id=task.task_id,
        idempotency_key="act2-f4-a",
        unattended_grant_id=signed.grant_id,
        now=_NOW,
    )
    assert first.verdict == "accepted"
    with pytest.raises(Act2Rejected, match="payment_already_succeeded"):
        await protocol.settle(
            token_payload=_l2_token(),
            amount="25.00",
            currency="CNY",
            payment_task_id=task.task_id,
            idempotency_key="act2-f4-b",
            unattended_grant_id=signed.grant_id,
            now=_NOW,
        )
    assert alipay.charge_count == 1

    acp_manager = await _manager()
    acp_task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="acp",
        amount="25.00",
        currency="usd",
        status=PaymentTaskStatus.CREATED,
    )
    await acp_manager.redis.set(
        f"{acp_manager._prefix}{acp_task.task_id}", acp_task.model_dump_json()
    )
    stripe = FakeStripeAuthority()
    stripe.seed(
        StripeReceipt(
            payment_intent_id="pi_acp_ok",
            charge_id="ch_acp_ok",
            amount="25.00",
            currency="usd",
            status="succeeded",
            shared_payment_token="spt_acp_test_token",
        )
    )
    acp = AcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=acp_manager,
        stripe_authority=stripe,
    )
    paid = await acp.settle(
        checkout_payload=_acp_checkout(),
        payment_task_id=acp_task.task_id,
        idempotency_key="acp-f4-a",
        human_confirmed=True,
        payment_intent_id="pi_acp_ok",
        now=_NOW,
    )
    assert paid.verdict == "accepted"
    with pytest.raises(AcpRejected, match="payment_already_succeeded"):
        await acp.settle(
            checkout_payload=_acp_checkout(id="cs_acp_2"),
            payment_task_id=acp_task.task_id,
            idempotency_key="acp-f4-b",
            human_confirmed=True,
            payment_intent_id="pi_acp_ok",
            now=_NOW,
        )


def test_f5_bind_rejects_recipient_network_and_order_mismatch() -> None:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="mpp",
        amount="25.00",
        currency="usdc",
        network=SupportedNetwork.BASE,
        recipient_wallet="0xrecipienttest",
        task_metadata={"checkout_id": "chk_1"},
    )
    with pytest.raises(OrderBindingRejected, match="recipient_mismatch"):
        bind_to_payment_task(
            task,
            amount="25.00",
            currency="usdc",
            recipient="0xother",
            network="base",
            order_id="chk_1",
        )
    with pytest.raises(OrderBindingRejected, match="network_mismatch"):
        bind_to_payment_task(
            task,
            amount="25.00",
            currency="usdc",
            recipient="0xrecipienttest",
            network="ethereum",
            order_id="chk_1",
        )
    with pytest.raises(OrderBindingRejected, match="order_mismatch"):
        bind_to_payment_task(
            task,
            amount="25.00",
            currency="usdc",
            recipient="0xrecipienttest",
            network="base",
            order_id="chk_other",
        )
    with pytest.raises(OrderBindingRejected, match="recipient_mismatch"):
        bind_to_payment_task(
            task,
            amount="25.00",
            currency="usdc",
            network="base",
            order_id="chk_1",
        )
    with pytest.raises(OrderBindingRejected, match="network_mismatch"):
        bind_to_payment_task(
            task,
            amount="25.00",
            currency="usdc",
            recipient="0xrecipienttest",
            order_id="chk_1",
        )


@pytest.mark.asyncio
async def test_f5_mpp_compares_challenge_recipient_to_the_task() -> None:
    manager = await _manager()
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="mpp",
        amount="25.00",
        currency="usdc",
        recipient_wallet="0xrecipienttest",
        network=SupportedNetwork.BASE,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    chain = FakeOnChainNode()
    chain.seed(
        OnChainReceipt(
            tx_hash="0xfakehashok",
            amount="25.00",
            asset="usdc",
            recipient="0xother",
            status="confirmed",
            network="base",
        )
    )
    protocol = MachinePaymentsProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), on_chain_authority=chain),
        payment_tasks=manager,
        on_chain_authority=chain,
    )
    from tests.protocols.test_machine_payments import (
        _challenge_header,
        _credential_header,
    )

    request = {
        "amount": "25.00",
        "currency": "usdc",
        "recipient": "0xother",
        "network": "base",
    }
    with pytest.raises(MachinePaymentRejected, match="recipient_mismatch"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_tempo_bad",
                    method="tempo",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_tempo_bad",
                    method="tempo",
                    request=request,
                    payload={"type": "hash", "hash": "0xfakehashok"},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-f5",
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_f7_unavailable_stripe_keeps_original_acp_status() -> None:
    manager = await _manager()
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="acp",
        amount="25.00",
        currency="usd",
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    stripe = UnavailableStripeAuthority()
    protocol = AcpProtocol(
        ledger=LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe),
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    with pytest.raises(AcpRejected, match="stripe_authority_unavailable"):
        await protocol.settle(
            checkout_payload=_acp_checkout(status="ready_for_payment"),
            payment_task_id=task.task_id,
            idempotency_key="acp-f7",
            human_confirmed=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED


@pytest.mark.asyncio
async def test_f8_refund_queries_only_retrieve_refund() -> None:
    class _SplitChannel(FakeGooglePayChannel):
        def __init__(self) -> None:
            super().__init__()
            self.payment_calls = 0
            self.refund_calls = 0

        async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
            self.payment_calls += 1
            raise RuntimeError("payment lookup must not run for a refund")

        async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
            self.refund_calls += 1
            return await FakeGooglePayChannel.retrieve_refund(self, refund_id)

    channel = _SplitChannel()
    channel.seed_refund(
        GooglePayReceipt(
            payment_id="gpay_refund_1",
            amount="25.00",
            currency="usd",
            status=STATUS_REFUND_COMPLETED,
        )
    )
    ledger = LedgerService(InMemoryLedgerRepository(), google_pay_authority=channel)
    receipt = channel_receipt_from_google_pay(
        idempotency_key="gpay-refund-f8",
        google_pay_receipt=GooglePayReceipt(
            payment_id="gpay_refund_1",
            amount="25.00",
            currency="usd",
            status=STATUS_REFUND_COMPLETED,
        ),
        direction=LedgerDirection.CREDIT,
    )
    parked = await ledger.note_receipt_arrived(receipt, now=_NOW)
    assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
    filled = await ledger.backfill_from_receipt(receipt, now=_NOW)
    assert filled.status is LedgerEntryStatus.SUCCEEDED
    assert channel.refund_calls >= 1
    assert channel.payment_calls == 0

    pay_channel = FakeGooglePayChannel()
    pay_channel.seed(
        GooglePayReceipt(
            payment_id="gpay_pay_ok",
            amount="25.00",
            currency="usd",
            status=STATUS_SUCCEEDED,
        )
    )
    pay_ledger = LedgerService(
        InMemoryLedgerRepository(), google_pay_authority=pay_channel
    )
    debit = channel_receipt_from_google_pay(
        idempotency_key="gpay-pay-f8",
        google_pay_receipt=GooglePayReceipt(
            payment_id="gpay_pay_ok",
            amount="25.00",
            currency="usd",
            status=STATUS_SUCCEEDED,
        ),
        direction=LedgerDirection.DEBIT,
    )
    parked_pay = await pay_ledger.note_receipt_arrived(debit, now=_NOW)
    assert parked_pay.status is LedgerEntryStatus.RECEIPT_UNFILLED

    class _PayOnly(FakeGooglePayChannel):
        def __init__(self) -> None:
            super().__init__()
            self.payment_calls = 0
            self.refund_calls = 0

        async def retrieve_receipt(self, payment_id: str) -> GooglePayReceipt | None:
            self.payment_calls += 1
            return await FakeGooglePayChannel.retrieve_receipt(self, payment_id)

        async def retrieve_refund(self, refund_id: str) -> GooglePayReceipt | None:
            self.refund_calls += 1
            raise RuntimeError("refund lookup must not run for a payment")

    debit_channel = _PayOnly()
    debit_channel.seed(
        GooglePayReceipt(
            payment_id="gpay_pay_ok",
            amount="25.00",
            currency="usd",
            status=STATUS_SUCCEEDED,
        )
    )
    debit_ledger = LedgerService(
        InMemoryLedgerRepository(), google_pay_authority=debit_channel
    )
    await debit_ledger.note_receipt_arrived(debit, now=_NOW)
    filled_pay = await debit_ledger.backfill_from_receipt(debit, now=_NOW)
    assert filled_pay.status is LedgerEntryStatus.SUCCEEDED
    assert debit_channel.payment_calls >= 1
    assert debit_channel.refund_calls == 0

    crossed = _PayOnly()
    crossed.seed(
        GooglePayReceipt(
            payment_id="gpay_pay_ok",
            amount="25.00",
            currency="usd",
            status=STATUS_REFUND_COMPLETED,
        )
    )
    crossed_ledger = LedgerService(
        InMemoryLedgerRepository(), google_pay_authority=crossed
    )
    with pytest.raises(GooglePayReceiptRejected, match="refund_status_on_payment"):
        await crossed_ledger.note_receipt_arrived(debit, now=_NOW)


def test_f9_on_chain_receipt_keeps_network_and_transfer_index() -> None:
    receipt = channel_receipt_from_on_chain(
        idempotency_key="chain-f9",
        on_chain_receipt=OnChainReceipt(
            tx_hash="0xfakehashok",
            amount="25.00",
            asset="usdc",
            recipient="0xrecipienttest",
            status="confirmed",
            network="base",
            transfer_index="3",
        ),
    )
    assert receipt.network == "base"
    assert receipt.transfer_index == "3"
    assert channel_event_id_for(receipt) == "base:0xfakehashok:3"
    bare = ChannelReceipt(
        idempotency_key="chain-f9",
        channel=LedgerChannel.ON_CHAIN,
        direction=LedgerDirection.DEBIT,
        amount="25.00",
        channel_succeeded=True,
        billing_transaction_id="0xfakehashok",
    )
    assert channel_event_id_for(bare) == "unknown:0xfakehashok:0"
