"""HTTP routes for ACP, UCP, ACT 2.0, and Machine Payments Protocol.

Uses the same fakes as the protocol library tests. No live Stripe,
Alipay, Google Pay, or chain calls. ACP and UCP stay human-in-the-loop.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakeredis import aioredis as fakeredis_async
from fastapi.testclient import TestClient

from acn.api import app
from acn.protocols.acp import AcpProtocol
from acn.protocols.act2 import Act2Protocol
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.machine_payments import MachinePaymentsProtocol
from acn.protocols.ucp import UcpProtocol
from acn.routes.dependencies import get_agent_service, verify_agent_api_key
from acn.services.act2_grant_service import Act2GrantService
from acn.services.alipay_receipt import FakeAlipayChannel, UnavailableAlipayChannel
from acn.services.google_pay_receipt import (
    STATUS_SUCCEEDED,
    FakeGooglePayChannel,
    GooglePayReceipt,
)
from acn.services.ledger_service import LedgerService
from acn.services.stripe_receipt import (
    FakeStripeAuthority,
    StripeReceipt,
    UnavailableStripeAuthority,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_ACP_TOKEN = "spt_acp_test_token"
_ACP_PI = "pi_acp_ok"
_UCP_PAY_ID = "gpay_pay_ok"
_UCP_TOKEN = "gpay_tok_test"
_MPP_SPT = "spt_agent_token"
_AUTH = {"Authorization": "Bearer buyer-key"}


def _agent_info(agent_id: str = "buyer-1") -> dict:
    return {"agent_id": agent_id, "owner": "user-1"}


def _acp_checkout(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "cs_acp_1",
        "status": "ready_for_payment",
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
        "payment_data": {"token": _ACP_TOKEN, "provider": "stripe"},
    }
    payload.update(overrides)
    return payload


def _ucp_discovery() -> dict[str, object]:
    return {
        "query": "fasteners",
        "products": [{"id": "prod_fasteners", "variants": [{"id": "var_fasteners"}]}],
    }


def _ucp_checkout(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "chk_ucp_1",
        "status": "completed",
        "currency": "USD",
        "totals": [{"type": "total", "amount": 2500}],
        "continue_url": "https://merchant.test/checkout/chk_ucp_1",
        "payment": {
            "instruments": [
                {
                    "id": "pi_gpay_1",
                    "handler_id": "gpay_handler",
                    "type": "card",
                    "credential": {"type": "token", "token": _UCP_TOKEN},
                }
            ]
        },
    }
    payload.update(overrides)
    return payload


def _act2_l2_token(**overrides: object) -> dict[str, object]:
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


def _b64url(payload: dict[str, object] | str) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def _mpp_expires() -> str:
    return (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mpp_headers() -> tuple[dict[str, str], dict[str, str]]:
    request = {
        "amount": "2500",
        "currency": "usd",
        "decimals": 2,
        "methodDetails": {
            "networkId": "profile_test_mpp",
            "paymentMethodTypes": ["card"],
        },
    }
    expires = _mpp_expires()
    challenge = (
        f'Payment id="ch_spt_ok", realm="merchant.test", '
        f'method="stripe", intent="charge", request="{_b64url(request)}", '
        f'expires="{expires}"'
    )
    body = {
        "challenge": {
            "id": "ch_spt_ok",
            "realm": "merchant.test",
            "method": "stripe",
            "intent": "charge",
            "request": _b64url(request),
            "expires": expires,
        },
        "payload": {"spt": _MPP_SPT},
        "source": "did:pkh:eip155:1:0xabc",
    }
    return (
        {"WWW-Authenticate": challenge},
        {"Authorization": f"Payment {_b64url(body)}"},
    )


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed_task(
    manager: PaymentTaskManager,
    *,
    amount: str = "25.00",
    currency: str = "usd",
) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="protocol route",
        amount=amount,
        currency=currency,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _wire_auth(agent_id: str = "buyer-1") -> None:
    app.dependency_overrides[verify_agent_api_key] = lambda: _agent_info(agent_id)


def _wire_runtime(monkeypatch: pytest.MonkeyPatch, manager: PaymentTaskManager) -> None:
    monkeypatch.setattr(
        "acn.routes.protocol_payments.get_payment_tasks",
        lambda: manager,
    )


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_protocol_routes_require_auth(client: TestClient) -> None:
    stub = AsyncMock()
    stub.get_agent_by_api_key = AsyncMock(return_value=None)
    stub.touch_alive = AsyncMock()
    app.dependency_overrides[get_agent_service] = lambda: stub

    missing = client.get("/api/v1/protocols")
    assert missing.status_code in {401, 422}

    invalid = client.get(
        "/api/v1/protocols/acp",
        headers={"Authorization": "Bearer bad-key"},
    )
    assert invalid.status_code == 401
    assert invalid.json()["error_code"] == "authentication_required"


@pytest.mark.asyncio
async def test_acp_parse_and_settle_call_existing_protocol(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    stripe.seed(
        StripeReceipt(
            payment_intent_id=_ACP_PI,
            charge_id="ch_acp_ok",
            amount="25.00",
            currency="usd",
            status="succeeded",
            shared_payment_token=_ACP_TOKEN,
        )
    )
    ledger = LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe)
    protocol = AcpProtocol(ledger=ledger, payment_tasks=manager, stripe_authority=stripe)
    protocol.parse = MagicMock(wraps=protocol.parse)
    protocol.settle = AsyncMock(wraps=protocol.settle)
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.acp_protocol = protocol

    parsed = client.post(
        "/api/v1/protocols/acp/parse",
        headers=_AUTH,
        json={"checkout_payload": _acp_checkout()},
    )
    assert parsed.status_code == 200
    assert parsed.json()["payment_success"] is False
    assert parsed.json()["checkout_session_id"] == "cs_acp_1"
    protocol.parse.assert_called_once()

    pending = client.post(
        "/api/v1/protocols/acp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _acp_checkout(),
            "payment_task_id": task.task_id,
            "idempotency_key": "acp-route-pending",
            "human_confirmed": False,
            "payment_intent_id": _ACP_PI,
        },
    )
    assert pending.status_code == 200
    assert pending.json()["verdict"] == "pending"
    assert pending.json()["reason"] == "human_confirmation_required"
    assert pending.json()["human_in_the_loop"] is True
    assert stripe.charge_count == 0

    accepted = client.post(
        "/api/v1/protocols/acp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _acp_checkout(status="completed"),
            "payment_task_id": task.task_id,
            "idempotency_key": "acp-route-ok",
            "human_confirmed": True,
            "payment_intent_id": _ACP_PI,
        },
    )
    assert accepted.status_code == 200
    assert accepted.json()["verdict"] == "accepted"
    assert accepted.json()["settlement_destination"] == "merchant_stripe_balance"
    assert protocol.settle.await_count == 2


@pytest.mark.asyncio
async def test_ucp_routes_keep_google_pay_human_gate(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    google_pay = FakeGooglePayChannel()
    google_pay.seed(
        GooglePayReceipt(
            payment_id=_UCP_PAY_ID,
            amount="25.00",
            currency="usd",
            status=STATUS_SUCCEEDED,
            token=_UCP_TOKEN,
        )
    )
    ledger = LedgerService(InMemoryLedgerRepository(), google_pay_authority=google_pay)
    protocol = UcpProtocol(ledger=ledger, payment_tasks=manager, google_pay=google_pay)
    protocol.parse_offer = MagicMock(wraps=protocol.parse_offer)
    protocol.settle = AsyncMock(wraps=protocol.settle)
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.ucp_protocol = protocol

    discovery = client.post(
        "/api/v1/protocols/ucp/parse-discovery",
        headers=_AUTH,
        json={"discovery_payload": _ucp_discovery()},
    )
    assert discovery.status_code == 200
    assert discovery.json()["payment_success"] is False
    protocol.parse_offer.assert_called_once()

    pending = client.post(
        "/api/v1/protocols/ucp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _ucp_checkout(),
            "payment_task_id": task.task_id,
            "idempotency_key": "ucp-route-pending",
            "payment_id": _UCP_PAY_ID,
            "human_completed": False,
        },
    )
    assert pending.status_code == 200
    assert pending.json()["verdict"] == "pending"
    assert pending.json()["reason"] == "human_in_google_pay"
    assert google_pay.retrieve_count == 0

    accepted = client.post(
        "/api/v1/protocols/ucp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _ucp_checkout(),
            "payment_task_id": task.task_id,
            "idempotency_key": "ucp-route-ok",
            "payment_id": _UCP_PAY_ID,
            "human_completed": True,
        },
    )
    assert accepted.status_code == 200
    assert accepted.json()["verdict"] == "accepted"
    assert accepted.json()["settlement_destination"] == "google_pay"
    assert protocol.settle.await_count == 2


@pytest.mark.asyncio
async def test_act2_settle_keeps_grant_gate(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    l2_task = await _seed_task(manager, currency="CNY")
    l1_task = await _seed_task(manager, currency="CNY")
    alipay = FakeAlipayChannel()
    ledger = LedgerService(InMemoryLedgerRepository(), alipay_authority=alipay)
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret="act2-grant-test-secret-must-be-32ch",
    )
    protocol = Act2Protocol(
        ledger=ledger,
        payment_tasks=manager,
        alipay=alipay,
        grants=grants,
    )
    protocol.parse = MagicMock(wraps=protocol.parse)
    protocol.settle = AsyncMock(wraps=protocol.settle)
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.act2_protocol = protocol
    app.state.act2_grant_service = grants

    parsed = client.post(
        "/api/v1/protocols/act2/parse",
        headers=_AUTH,
        json={"token_payload": _act2_l2_token()},
    )
    assert parsed.status_code == 200
    assert parsed.json()["authorization_level"] == "L2"
    assert parsed.json()["payment_success"] is False
    protocol.parse.assert_called_once()

    pending_l2 = client.post(
        "/api/v1/protocols/act2/settle",
        headers=_AUTH,
        json={
            "token_payload": _act2_l2_token(),
            "amount": "25.00",
            "currency": "CNY",
            "payment_task_id": l2_task.task_id,
            "idempotency_key": "act2-route-l2",
        },
    )
    assert pending_l2.status_code == 200
    assert pending_l2.json()["verdict"] == "pending"
    assert pending_l2.json()["reason"] == "missing_acn_grant"
    assert pending_l2.json()["settlement_destination"] == "alipay"

    pending = client.post(
        "/api/v1/protocols/act2/settle",
        headers=_AUTH,
        json={
            "token_payload": {
                "authorization_level": "L1",
                "payment_proof": "proof_l1",
                "currency": "CNY",
            },
            "amount": "25.00",
            "currency": "CNY",
            "payment_task_id": l1_task.task_id,
            "idempotency_key": "act2-route-l1",
        },
    )
    assert pending.status_code == 200
    assert pending.json()["verdict"] == "pending"
    assert pending.json()["reason"] == "user_confirmation_required"
    assert protocol.settle.await_count == 2


@pytest.mark.asyncio
async def test_act2_http_dual_grant_can_settle_with_local_fake(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager, currency="CNY")
    alipay = FakeAlipayChannel()
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret="act2-grant-test-secret-must-be-32ch",
    )
    pending = await grants.create_pending(
        agent_id="buyer-1",
        merchant_id="seller-1",
        max_amount="100.00",
        currency="CNY",
        expires_at=datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
        created_by="internal",
        now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )
    signed = await grants.sign(
        pending.grant_id,
        owner_sub="auth0|alipay-owner",
        agent_owner="auth0|alipay-owner",
        now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )
    ledger = LedgerService(InMemoryLedgerRepository(), alipay_authority=alipay)
    protocol = Act2Protocol(
        ledger=ledger,
        payment_tasks=manager,
        alipay=alipay,
        grants=grants,
    )
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.act2_protocol = protocol

    accepted = client.post(
        "/api/v1/protocols/act2/settle",
        headers=_AUTH,
        json={
            "token_payload": _act2_l2_token(),
            "amount": "25.00",
            "currency": "CNY",
            "payment_task_id": task.task_id,
            "idempotency_key": "act2-route-dual-grant",
            "acn_grant_id": signed.grant_id,
            "spent_amount": "0",
            "used_count": 0,
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["verdict"] == "accepted"
    assert accepted.json()["ledger_entry_status"] == "succeeded"
    assert alipay.charge_count == 1


@pytest.mark.asyncio
async def test_act2_http_self_report_cannot_succeed_without_channel_authority(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager, currency="CNY")
    closed = UnavailableAlipayChannel()
    grants = Act2GrantService(
        fakeredis_async.FakeRedis(decode_responses=True),
        signing_secret="act2-grant-test-secret-must-be-32ch",
    )
    pending = await grants.create_pending(
        agent_id="buyer-1",
        merchant_id="seller-1",
        max_amount="100.00",
        currency="CNY",
        expires_at=datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
        created_by="internal",
        now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )
    signed = await grants.sign(
        pending.grant_id,
        owner_sub="auth0|alipay-owner",
        agent_owner="auth0|alipay-owner",
        now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )
    ledger = LedgerService(InMemoryLedgerRepository(), alipay_authority=closed)
    protocol = Act2Protocol(
        ledger=ledger,
        payment_tasks=manager,
        alipay=closed,
        grants=grants,
    )
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.act2_protocol = protocol

    refused = client.post(
        "/api/v1/protocols/act2/settle",
        headers=_AUTH,
        json={
            "token_payload": _act2_l2_token(success=True, trade_no="2026claimed"),
            "amount": "25.00",
            "currency": "CNY",
            "payment_task_id": task.task_id,
            "idempotency_key": "act2-route-self-report",
            "acn_grant_id": signed.grant_id,
        },
    )
    assert refused.status_code == 200, refused.text
    assert refused.json()["verdict"] != "accepted"
    assert refused.json()["ledger_entry_status"] != "succeeded"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED


@pytest.mark.asyncio
async def test_mpp_parse_and_settle_call_existing_protocol(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    ledger = LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe)
    protocol = MachinePaymentsProtocol(
        ledger=ledger,
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    # Local fake is injected only in this test. The running app uses a
    # fail-closed authority and must not treat spt_ as money success.
    protocol.parse_challenge = MagicMock(wraps=protocol.parse_challenge)
    protocol.settle = AsyncMock(wraps=protocol.settle)
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.machine_payments_protocol = protocol
    challenge_headers, credential_headers = _mpp_headers()

    parsed = client.post(
        "/api/v1/protocols/mpp/parse-challenge",
        headers=_AUTH,
        json={"status_code": 402, "challenge_headers": challenge_headers},
    )
    assert parsed.status_code == 200
    assert parsed.json()["protocol"] == "Machine Payments Protocol"
    assert parsed.json()["challenges"][0]["method"] == "stripe"
    assert parsed.json()["payment_success"] is False
    protocol.parse_challenge.assert_called_once()

    accepted = client.post(
        "/api/v1/protocols/mpp/settle",
        headers=_AUTH,
        json={
            "status_code": 402,
            "challenge_headers": challenge_headers,
            "credential_headers": credential_headers,
            "payment_task_id": task.task_id,
            "idempotency_key": "mpp-route-ok",
        },
    )
    assert accepted.status_code == 200
    assert accepted.json()["verdict"] == "accepted"
    assert accepted.json()["settlement_destination"] == "merchant_stripe_balance"
    protocol.settle.assert_awaited_once()


@pytest.mark.asyncio
async def test_settle_rejects_non_buyer(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    ledger = LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe)
    protocol = AcpProtocol(ledger=ledger, payment_tasks=manager, stripe_authority=stripe)
    _wire_auth("seller-1")
    _wire_runtime(monkeypatch, manager)
    app.state.acp_protocol = protocol
    response = client.post(
        "/api/v1/protocols/acp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _acp_checkout(),
            "payment_task_id": task.task_id,
            "idempotency_key": "acp-route-mismatch",
        },
    )
    assert response.status_code == 403
    assert response.json()["error_code"] == "from_agent_mismatch"


def test_protocol_catalog_is_readable(client: TestClient) -> None:
    _wire_auth()
    listing = client.get("/api/v1/protocols", headers=_AUTH)
    assert listing.status_code == 200
    names = {item["protocol"] for item in listing.json()["protocols"]}
    assert names == {"ACP", "UCP", "ACT 2.0", "Machine Payments Protocol"}
    acp = client.get("/api/v1/protocols/acp", headers=_AUTH)
    assert acp.status_code == 200
    assert acp.json()["human_in_the_loop"] is True
    ucp = client.get("/api/v1/protocols/ucp", headers=_AUTH)
    assert ucp.json()["human_in_the_loop"] is True
    mpp = client.get("/api/v1/protocols/mpp", headers=_AUTH)
    assert "Merchant Payment Processor" in mpp.json()["ap2_role_distinction"]


@pytest.mark.asyncio
async def test_acp_unavailable_stripe_returns_clear_error_and_keeps_status(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = UnavailableStripeAuthority()
    ledger = LedgerService(InMemoryLedgerRepository(), stripe_authority=stripe)
    protocol = AcpProtocol(
        ledger=ledger, payment_tasks=manager, stripe_authority=stripe
    )
    _wire_auth()
    _wire_runtime(monkeypatch, manager)
    app.state.acp_protocol = protocol
    response = client.post(
        "/api/v1/protocols/acp/settle",
        headers=_AUTH,
        json={
            "checkout_payload": _acp_checkout(status="ready_for_payment"),
            "payment_task_id": task.task_id,
            "idempotency_key": "acp-route-unavailable",
            "human_confirmed": True,
        },
    )
    assert response.status_code == 400
    assert response.json()["details"]["reason"] == "stripe_authority_unavailable"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED


def test_running_app_does_not_wire_fake_payment_authorities() -> None:
    import inspect

    from acn import api as api_module

    source = inspect.getsource(api_module.lifespan)
    assert "FakeAlipayChannel" not in source
    assert "FakeStripeAuthority" not in source
    assert "FakeOnChainNode" not in source
    assert "FakeGooglePayChannel" not in source
    assert "UnavailableAlipayChannel" in source
    assert "UnavailableStripeAuthority" in source
    assert "UnavailableOnChainNode" in source
    assert "UnavailableGooglePayChannel" in source
