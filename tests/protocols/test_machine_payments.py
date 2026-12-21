"""Machine Payments Protocol handshake and wallet-layer acceptance.

No live Stripe, Tempo, or chain calls. AP2 PaymentTask is the event
source. This module is not AP2's Merchant Payment Processor role.
"""

from __future__ import annotations

import base64
import inspect
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

import acn.protocols.ap2.core as ap2_core
from acn.core.entities.ledger_entry import LedgerChannel, LedgerEntryStatus
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.protocols.machine_payments import (
    PROTOCOL_DISPLAY_NAME,
    MachinePaymentRejected,
    MachinePaymentsProtocol,
    parse_http_402_challenge,
)
from acn.protocols.machine_payments.handshake import parse_payment_credential
from acn.services.ledger_service import LedgerService
from acn.services.on_chain_receipt import FakeOnChainNode, OnChainReceipt
from acn.services.stripe_receipt import FakeStripeAuthority
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_EXPIRES = "2026-12-19T13:00:00Z"
_TX = "0xfakehashok"
_RECIPIENT = "0xrecipienttest"
_SPT = "spt_agent_token"


def _b64url(payload: dict[str, object] | str) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def _stripe_request() -> dict[str, object]:
    return {
        "amount": "2500",
        "currency": "usd",
        "decimals": 2,
        "methodDetails": {
            "networkId": "profile_test_mpp",
            "paymentMethodTypes": ["card"],
        },
    }


def _tempo_request() -> dict[str, object]:
    return {
        "amount": "25.00",
        "currency": "usdc",
        "recipient": _RECIPIENT,
    }


def _challenge_header(
    *,
    challenge_id: str,
    method: str,
    request: dict[str, object],
    expires: str | None = _EXPIRES,
    opaque: str | None = None,
    digest: str | None = None,
) -> str:
    header = (
        f'Payment id="{challenge_id}", realm="merchant.test", '
        f'method="{method}", intent="charge", request="{_b64url(request)}"'
    )
    if expires:
        header += f', expires="{expires}"'
    if opaque:
        header += f', opaque="{opaque}"'
    if digest:
        header += f', digest="{digest}"'
    return header


def _credential_header(
    *,
    challenge_id: str,
    method: str,
    request: dict[str, object],
    payload: dict[str, object],
    realm: str = "merchant.test",
    intent: str = "charge",
    expires: str | None = _EXPIRES,
    opaque: str | None = None,
    digest: str | None = None,
    request_b64: str | None = None,
) -> str:
    challenge: dict[str, object] = {
        "id": challenge_id,
        "realm": realm,
        "method": method,
        "intent": intent,
        "request": request_b64 or _b64url(request),
    }
    if expires:
        challenge["expires"] = expires
    if opaque:
        challenge["opaque"] = opaque
    if digest:
        challenge["digest"] = digest
    body = {
        "challenge": challenge,
        "payload": payload,
        "source": "did:pkh:eip155:1:0xabc",
    }
    return f"Payment {_b64url(body)}"


async def _manager() -> PaymentTaskManager:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return PaymentTaskManager(redis=redis, discovery=AsyncMock())


async def _seed_task(
    manager: PaymentTaskManager, *, currency: str = "usd"
) -> PaymentTask:
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="machine payment",
        amount="25.00",
        currency=currency,
        status=PaymentTaskStatus.CREATED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    return task


def _protocol(
    *,
    stripe: FakeStripeAuthority | None = None,
    chain: FakeOnChainNode | None = None,
    manager: PaymentTaskManager,
) -> tuple[MachinePaymentsProtocol, LedgerService, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(
        repo,
        stripe_authority=stripe,
        on_chain_authority=chain,
    )
    protocol = MachinePaymentsProtocol(
        ledger=ledger,
        payment_tasks=manager,
        stripe_authority=stripe,
        on_chain_authority=chain,
    )
    return protocol, ledger, repo


def test_402_challenge_parsed_and_non_402_rejected() -> None:
    request = _stripe_request()
    headers = {
        "WWW-Authenticate": _challenge_header(
            challenge_id="ch_stripe_1",
            method="stripe",
            request=request,
        )
    }
    parsed = parse_http_402_challenge(status_code=402, headers=headers)
    assert len(parsed) == 1
    assert parsed[0].challenge_id == "ch_stripe_1"
    assert parsed[0].method == "stripe"
    assert parsed[0].request["currency"] == "usd"

    with pytest.raises(MachinePaymentRejected, match="not_http_402"):
        parse_http_402_challenge(status_code=200, headers=headers)
    with pytest.raises(MachinePaymentRejected, match="not_http_402"):
        parse_http_402_challenge(status_code=401, headers=headers)


def test_402_without_expires_is_rejected() -> None:
    request = _stripe_request()
    headers = {
        "WWW-Authenticate": _challenge_header(
            challenge_id="ch_no_expires",
            method="stripe",
            request=request,
            expires=None,
        )
    }
    with pytest.raises(MachinePaymentRejected, match="missing_expires"):
        parse_http_402_challenge(status_code=402, headers=headers)


def test_unknown_scheme_and_unusable_method_fail_closed() -> None:
    with pytest.raises(MachinePaymentRejected, match="unknown_scheme"):
        parse_http_402_challenge(
            status_code=402,
            headers={"WWW-Authenticate": 'Bearer realm="merchant.test"'},
        )
    with pytest.raises(MachinePaymentRejected, match="no_usable_method"):
        parse_http_402_challenge(
            status_code=402,
            headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_paypal",
                    method="paypal",
                    request={"amount": "2500", "currency": "usd", "decimals": 2},
                )
            },
        )


def test_ap2_merchant_payment_processor_naming_is_not_overwritten() -> None:
    source = inspect.getsource(ap2_core)
    assert "Machine Payments Protocol" not in source
    assert not hasattr(ap2_core, "MPP")
    assert not hasattr(ap2_core, "MachinePaymentsProtocol")
    assert PROTOCOL_DISPLAY_NAME == "Machine Payments Protocol"
    assert MachinePaymentsProtocol.__module__ == (
        "acn.protocols.machine_payments.protocol"
    )
    assert PaymentTask.__module__ == "acn.protocols.ap2.core"


@pytest.mark.asyncio
async def test_spt_credential_accepted_only_after_stripe_receipt_matches() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    challenge_headers = {
        "WWW-Authenticate": _challenge_header(
            challenge_id="ch_spt_ok",
            method="stripe",
            request=request,
        )
    }
    credential_headers = {
        "Authorization": _credential_header(
            challenge_id="ch_spt_ok",
            method="stripe",
            request=request,
            payload={"spt": _SPT},
        )
    }

    parsed_only = protocol.parse_challenge(
        status_code=402,
        headers=challenge_headers,
    )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.CREATED
    assert parsed_only[0].method == "stripe"

    result = await protocol.settle(
        status_code=402,
        challenge_headers=challenge_headers,
        credential_headers=credential_headers,
        payment_task_id=task.task_id,
        idempotency_key="mpp-spt-1",
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.settlement_destination == "merchant_stripe_balance"
    assert result.channel is LedgerChannel.STRIPE
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert result.payment_task is not None
    assert result.payment_task.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert result.payment_task.task_metadata["protocol"] == PROTOCOL_DISPLAY_NAME
    replay = await protocol.settle(
        status_code=402,
        challenge_headers=challenge_headers,
        credential_headers=credential_headers,
        payment_task_id=task.task_id,
        idempotency_key="mpp-spt-1",
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert stripe.charge_count == 1
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_spt_second_key_cannot_charge_an_already_paid_task() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    challenge_headers = {
        "WWW-Authenticate": _challenge_header(
            challenge_id="ch_spt_paid",
            method="stripe",
            request=request,
        )
    }
    credential_headers = {
        "Authorization": _credential_header(
            challenge_id="ch_spt_paid",
            method="stripe",
            request=request,
            payload={"spt": _SPT},
        )
    }
    first = await protocol.settle(
        status_code=402,
        challenge_headers=challenge_headers,
        credential_headers=credential_headers,
        payment_task_id=task.task_id,
        idempotency_key="mpp-spt-paid-a",
        now=_NOW,
    )
    assert first.verdict == "accepted"
    assert stripe.charge_count == 1
    with pytest.raises(MachinePaymentRejected, match="payment_already_succeeded"):
        await protocol.settle(
            status_code=402,
            challenge_headers=challenge_headers,
            credential_headers=credential_headers,
            payment_task_id=task.task_id,
            idempotency_key="mpp-spt-paid-b",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stripe.charge_count == 1
    assert repo.stored_count() == 1
    assert await repo.get_by_idempotency_key("mpp-spt-paid-b") is None


@pytest.mark.asyncio
async def test_spt_requires_action_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority(default_status="requires_action")
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    result = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_spt_3ds",
                method="stripe",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_spt_3ds",
                method="stripe",
                request=request,
                payload={"spt": _SPT},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-spt-3ds",
        now=_NOW,
    )
    assert result.verdict == "pending"
    assert result.reason == "requires_action"
    assert result.ledger_entry is None
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert await repo.get_by_idempotency_key("mpp-spt-3ds") is None


@pytest.mark.asyncio
async def test_stablecoin_credential_accepted_only_after_on_chain_confirmation() -> None:
    manager = await _manager()
    task = await _seed_task(manager, currency="usdc")
    chain = FakeOnChainNode()
    chain.seed(
        OnChainReceipt(
            tx_hash=_TX,
            amount="25.00",
            asset="usdc",
            recipient=_RECIPIENT,
            status="confirmed",
        )
    )
    protocol, _ledger, repo = _protocol(chain=chain, manager=manager)
    request = _tempo_request()
    result = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": [
                _challenge_header(
                    challenge_id="ch_tempo_ok",
                    method="tempo",
                    request=request,
                ),
                _challenge_header(
                    challenge_id="ch_stripe_alt",
                    method="stripe",
                    request=_stripe_request(),
                ),
            ]
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_tempo_ok",
                method="tempo",
                request=request,
                payload={"type": "hash", "hash": _TX},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-chain-1",
        now=_NOW,
    )
    assert result.verdict == "accepted"
    assert result.settlement_destination == "chain"
    assert result.channel is LedgerChannel.ON_CHAIN
    assert result.ledger_entry is not None
    assert result.ledger_entry.status is LedgerEntryStatus.SUCCEEDED
    assert result.payment_task is not None
    assert result.payment_task.tx_hash == _TX
    replay = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_tempo_ok",
                method="tempo",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_tempo_ok",
                method="tempo",
                request=request,
                payload={"type": "hash", "hash": _TX},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-chain-1",
        now=_NOW,
    )
    assert replay.verdict == "accepted"
    assert repo.stored_count() == 1


@pytest.mark.asyncio
async def test_on_chain_unconfirmed_stays_pending() -> None:
    manager = await _manager()
    task = await _seed_task(manager, currency="usdc")
    chain = FakeOnChainNode()
    chain.seed(
        OnChainReceipt(
            tx_hash=_TX,
            amount="25.00",
            asset="usdc",
            recipient=_RECIPIENT,
            status="pending",
        )
    )
    protocol, _ledger, repo = _protocol(chain=chain, manager=manager)
    request = _tempo_request()
    result = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_tempo_pending",
                method="tempo",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_tempo_pending",
                method="tempo",
                request=request,
                payload={"type": "hash", "hash": _TX},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-chain-pending",
        now=_NOW,
    )
    assert result.verdict == "pending"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_PENDING
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stored.status is not PaymentTaskStatus.PAYMENT_FAILED
    assert await repo.get_by_idempotency_key("mpp-chain-pending") is None


@pytest.mark.asyncio
async def test_challenge_with_no_usable_credential_rejected() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, _repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    with pytest.raises(MachinePaymentRejected, match="missing_spt"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_spt_empty",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_spt_empty",
                    method="stripe",
                    request=request,
                    payload={"externalId": "order-1"},
                )
            },
            payment_task_id=task.task_id,
            now=_NOW,
        )
    with pytest.raises(MachinePaymentRejected, match="missing_credential"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_spt_empty",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={},
            payment_task_id=task.task_id,
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_payload_claiming_success_cannot_override_authority() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority(default_status="canceled")
    protocol, _ledger, _repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    result = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_spt_claim",
                method="stripe",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_spt_claim",
                method="stripe",
                request=request,
                payload={"spt": _SPT, "status": "success"},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-spt-claim",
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


@pytest.mark.asyncio
async def test_stablecoin_payload_success_cannot_override_node() -> None:
    manager = await _manager()
    task = await _seed_task(manager, currency="usdc")
    chain = FakeOnChainNode()
    chain.seed(
        OnChainReceipt(
            tx_hash=_TX,
            amount="25.00",
            asset="usdc",
            recipient=_RECIPIENT,
            status="failed",
        )
    )
    protocol, _ledger, _repo = _protocol(chain=chain, manager=manager)
    request = _tempo_request()
    result = await protocol.settle(
        status_code=402,
        challenge_headers={
            "WWW-Authenticate": _challenge_header(
                challenge_id="ch_tempo_claim",
                method="tempo",
                request=request,
            )
        },
        credential_headers={
            "Authorization": _credential_header(
                challenge_id="ch_tempo_claim",
                method="tempo",
                request=request,
                payload={"type": "hash", "hash": _TX, "status": "success"},
            )
        },
        payment_task_id=task.task_id,
        idempotency_key="mpp-chain-claim",
        claimed_success=True,
        now=_NOW,
    )
    assert result.verdict == "failed"
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is PaymentTaskStatus.PAYMENT_FAILED


@pytest.mark.asyncio
async def test_challenge_amount_must_match_the_payment_task() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    request["amount"] = "100"
    request["currency"] = "eur"
    with pytest.raises(MachinePaymentRejected, match="mismatch"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_eur",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_eur",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-eur-1",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stripe.charge_count == 0
    assert await repo.get_by_idempotency_key("mpp-eur-1") is None


@pytest.mark.asyncio
async def test_expired_challenge_cannot_settle() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    expires = "2026-12-19T11:00:00Z"
    with pytest.raises(MachinePaymentRejected, match="challenge_expired"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_spt_expired",
                    method="stripe",
                    request=request,
                    expires=expires,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_spt_expired",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                    expires=expires,
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-expired-1",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stripe.charge_count == 0
    assert await repo.get_by_idempotency_key("mpp-expired-1") is None


@pytest.mark.asyncio
async def test_missing_expires_cannot_settle() -> None:
    manager = await _manager()
    task = await _seed_task(manager)
    stripe = FakeStripeAuthority()
    protocol, _ledger, repo = _protocol(stripe=stripe, manager=manager)
    request = _stripe_request()
    with pytest.raises(MachinePaymentRejected, match="missing_expires"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_spt_no_expires",
                    method="stripe",
                    request=request,
                    expires=None,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_spt_no_expires",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                    expires=None,
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-no-expires-1",
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert stripe.charge_count == 0
    assert await repo.get_by_idempotency_key("mpp-no-expires-1") is None


def test_credential_must_echo_challenge_parameters() -> None:
    request = _stripe_request()
    headers = {
        "WWW-Authenticate": _challenge_header(
            challenge_id="ch_bind",
            method="stripe",
            request=request,
            expires="2026-12-19T13:00:00Z",
            opaque="b3BhcXVl",
            digest="sha-256=:abc:",
        )
    }
    challenges = parse_http_402_challenge(status_code=402, headers=headers)
    with pytest.raises(MachinePaymentRejected, match="request_mismatch"):
        parse_payment_credential(
            headers={
                "Authorization": _credential_header(
                    challenge_id="ch_bind",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                    expires="2026-12-19T13:00:00Z",
                    opaque="b3BhcXVl",
                    digest="sha-256=:abc:",
                    request_b64=_b64url({"amount": "1", "currency": "usd"}),
                )
            },
            challenges=challenges,
        )
    with pytest.raises(MachinePaymentRejected, match="realm_mismatch"):
        parse_payment_credential(
            headers={
                "Authorization": _credential_header(
                    challenge_id="ch_bind",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                    realm="other.test",
                    expires="2026-12-19T13:00:00Z",
                    opaque="b3BhcXVl",
                    digest="sha-256=:abc:",
                )
            },
            challenges=challenges,
        )
    with pytest.raises(MachinePaymentRejected, match="intent_mismatch"):
        parse_payment_credential(
            headers={
                "Authorization": _credential_header(
                    challenge_id="ch_bind",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT},
                    intent="session",
                    expires="2026-12-19T13:00:00Z",
                    opaque="b3BhcXVl",
                    digest="sha-256=:abc:",
                )
            },
            challenges=challenges,
        )


@pytest.mark.asyncio
async def test_unavailable_stripe_cannot_record_spt_success() -> None:
    from acn.services.stripe_receipt import UnavailableStripeAuthority

    manager = await _manager()
    task = await _seed_task(manager)
    stripe = UnavailableStripeAuthority()
    repo = InMemoryLedgerRepository()
    ledger = LedgerService(repo, stripe_authority=stripe)
    protocol = MachinePaymentsProtocol(
        ledger=ledger,
        payment_tasks=manager,
        stripe_authority=stripe,
    )
    request = _stripe_request()
    with pytest.raises(MachinePaymentRejected, match="stripe_authority_unavailable"):
        await protocol.settle(
            status_code=402,
            challenge_headers={
                "WWW-Authenticate": _challenge_header(
                    challenge_id="ch_spt_closed",
                    method="stripe",
                    request=request,
                )
            },
            credential_headers={
                "Authorization": _credential_header(
                    challenge_id="ch_spt_closed",
                    method="stripe",
                    request=request,
                    payload={"spt": _SPT, "status": "success"},
                )
            },
            payment_task_id=task.task_id,
            idempotency_key="mpp-closed-1",
            claimed_success=True,
            now=_NOW,
        )
    stored = await manager.get_task(task.task_id)
    assert stored is not None
    assert stored.status is not PaymentTaskStatus.PAYMENT_CONFIRMED
    assert await repo.get_by_idempotency_key("mpp-closed-1") is None
