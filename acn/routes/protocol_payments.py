"""HTTP routes for ACP, UCP, ACT 2.0, and Machine Payments Protocol.

Handlers stay thin. Parse and settle call the existing protocol
libraries. ACP and UCP remain human-in-the-loop: settle does not
charge until the caller passes the existing human confirmation
flags. ACT 2.0 L2/L3 unattended charge stays grant-gated inside
``Act2Protocol``. MPP here is Machine Payments Protocol, not AP2's
Merchant Payment Processor. ACN books and issues instructions; it
does not hold coins.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog  # type: ignore[import-untyped]
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator

from ..core.errors import ACN_DEFAULT_RESPONSES, ACNHTTPError, ErrorCode
from ..core.validators import check_dict_size_64k
from ..protocols.acp import (
    PROTOCOL_DISPLAY_NAME as ACP_DISPLAY_NAME,
)
from ..protocols.acp import (
    SETTLEMENT_DESTINATION as ACP_SETTLEMENT_DESTINATION,
)
from ..protocols.acp import AcpProtocol, AcpRejected, AcpSettlement
from ..protocols.act2 import (
    PROTOCOL_DISPLAY_NAME as ACT2_DISPLAY_NAME,
)
from ..protocols.act2 import (
    SETTLEMENT_DESTINATION as ACT2_SETTLEMENT_DESTINATION,
)
from ..protocols.act2 import Act2Protocol, Act2Rejected, Act2Settlement
from ..protocols.ap2.core import PaymentTask
from ..protocols.machine_payments import (
    AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE,
    MachinePaymentChallenge,
    MachinePaymentRejected,
    MachinePaymentSettlement,
    MachinePaymentsProtocol,
)
from ..protocols.machine_payments import (
    PROTOCOL_DISPLAY_NAME as MPP_DISPLAY_NAME,
)
from ..protocols.ucp import (
    PROTOCOL_DISPLAY_NAME as UCP_DISPLAY_NAME,
)
from ..protocols.ucp import (
    SETTLEMENT_DESTINATION as UCP_SETTLEMENT_DESTINATION,
)
from ..protocols.ucp import (
    UcpAfterSales,
    UcpCheckout,
    UcpDiscovery,
    UcpProtocol,
    UcpRejected,
    UcpSettlement,
    parse_after_sales,
)
from ..services.stripe_receipt import StripeReceiptRejected
from .dependencies import AgentApiKeyDep, get_payment_tasks, limiter

router = APIRouter(
    prefix="/api/v1/protocols",
    tags=["protocols"],
    responses=ACN_DEFAULT_RESPONSES,
)
logger = structlog.get_logger()

_PROTOCOL_REJECTED = (
    AcpRejected,
    UcpRejected,
    Act2Rejected,
    MachinePaymentRejected,
)


def get_acp_protocol(request: Request) -> AcpProtocol:
    """Return the lifespan-wired ACP protocol instance."""
    return _require_state(request, "acp_protocol", AcpProtocol)


def get_ucp_protocol(request: Request) -> UcpProtocol:
    """Return the lifespan-wired UCP protocol instance."""
    return _require_state(request, "ucp_protocol", UcpProtocol)


def get_act2_protocol(request: Request) -> Act2Protocol:
    """Return the lifespan-wired ACT 2.0 protocol instance."""
    return _require_state(request, "act2_protocol", Act2Protocol)


def get_machine_payments_protocol(request: Request) -> MachinePaymentsProtocol:
    """Return the lifespan-wired Machine Payments Protocol instance."""
    return _require_state(request, "machine_payments_protocol", MachinePaymentsProtocol)


def _require_state(request: Request, name: str, expected: type) -> Any:
    value = getattr(request.app.state, name, None)
    if not isinstance(value, expected):
        raise RuntimeError(f"{name} not initialized")
    return value


class AcpParseRequest(BaseModel):
    checkout_payload: dict[str, Any]

    @field_validator("checkout_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("checkout_payload", v)


class AcpSettleRequest(BaseModel):
    checkout_payload: dict[str, Any]
    payment_task_id: str = Field(..., max_length=128)
    idempotency_key: str = Field(..., max_length=128)
    human_confirmed: bool = False
    payment_intent_id: str | None = Field(default=None, max_length=128)
    charge_id: str | None = Field(default=None, max_length=128)
    payment_method_id: str | None = Field(default=None, max_length=128)

    @field_validator("checkout_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("checkout_payload", v)


class UcpDiscoveryRequest(BaseModel):
    discovery_payload: dict[str, Any]
    payment_task_id: str | None = Field(default=None, max_length=128)

    @field_validator("discovery_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("discovery_payload", v)


class UcpCheckoutParseRequest(BaseModel):
    checkout_payload: dict[str, Any]

    @field_validator("checkout_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("checkout_payload", v)


class UcpSettleRequest(BaseModel):
    checkout_payload: dict[str, Any]
    payment_task_id: str = Field(..., max_length=128)
    idempotency_key: str = Field(..., max_length=128)
    payment_id: str = Field(..., max_length=128)
    human_completed: bool = False

    @field_validator("checkout_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("checkout_payload", v)


class UcpAfterSalesParseRequest(BaseModel):
    order_payload: dict[str, Any]

    @field_validator("order_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("order_payload", v)


class UcpAfterSalesRequest(BaseModel):
    order_payload: dict[str, Any]
    payment_task_id: str = Field(..., max_length=128)
    idempotency_key: str = Field(..., max_length=128)
    refund_id: str = Field(..., max_length=128)

    @field_validator("order_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("order_payload", v)


class Act2ParseRequest(BaseModel):
    token_payload: dict[str, Any]

    @field_validator("token_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("token_payload", v)


class Act2SettleRequest(BaseModel):
    token_payload: dict[str, Any]
    amount: str = Field(..., max_length=64)
    currency: str = Field(..., max_length=16)
    payment_task_id: str = Field(..., max_length=128)
    idempotency_key: str = Field(..., max_length=128)
    out_trade_no: str | None = Field(default=None, max_length=128)
    spent_amount: str = Field(default="0", max_length=64)
    used_count: int = Field(default=0, ge=0)
    acn_grant_id: str | None = Field(default=None, max_length=128)

    @field_validator("token_payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return check_dict_size_64k("token_payload", v)


class MppChallengeParseRequest(BaseModel):
    status_code: int = Field(default=402, ge=100, le=599)
    challenge_headers: dict[str, str]

    @field_validator("challenge_headers")
    @classmethod
    def _headers_size(cls, v: dict[str, str]) -> dict[str, str]:
        return check_dict_size_64k("challenge_headers", v)


class MppSettleRequest(BaseModel):
    status_code: int = Field(default=402, ge=100, le=599)
    challenge_headers: dict[str, str]
    credential_headers: dict[str, str]
    payment_task_id: str = Field(..., max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("challenge_headers", "credential_headers")
    @classmethod
    def _headers_size(cls, v: dict[str, str]) -> dict[str, str]:
        return check_dict_size_64k("headers", v)


@router.get("")
@limiter.limit("60/minute")
async def list_protocols(
    request: Request,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """List the four mounted commerce protocols and their HTTP entry points."""
    del request
    return {
        "protocols": [
            _acp_descriptor(),
            _ucp_descriptor(),
            _act2_descriptor(),
            _mpp_descriptor(),
        ]
    }


@router.get("/acp")
@limiter.limit("60/minute")
async def get_acp_protocol_info(
    request: Request,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Read ACP protocol metadata. Parsing a token is not payment."""
    del request
    return _acp_descriptor()


@router.post("/acp/parse")
@limiter.limit("60/minute")
async def parse_acp_checkout(
    request: Request,
    body: AcpParseRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse an ACP checkout token. The parse itself is not payment."""
    protocol = get_acp_protocol(request)
    try:
        checkout = protocol.parse(body.checkout_payload)
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return {
        "protocol": ACP_DISPLAY_NAME,
        "checkout_session_id": checkout.checkout_session_id,
        "status": checkout.status,
        "currency": checkout.currency,
        "amount": checkout.amount,
        "provider": checkout.provider,
        "credential_type": checkout.credential_type,
        "fulfillment_confirmed": checkout.fulfillment_confirmed,
        "order_id": checkout.order_id,
        "payment_success": False,
    }


@router.post("/acp/settle")
@limiter.limit("30/minute")
async def settle_acp_checkout(
    request: Request,
    body: AcpSettleRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Settle ACP through ``AcpProtocol.settle``. Human confirmation stays required."""
    protocol = get_acp_protocol(request)
    await _require_buyer_task(get_payment_tasks(), body.payment_task_id, agent_info)
    try:
        result = await protocol.settle(
            checkout_payload=body.checkout_payload,
            payment_task_id=body.payment_task_id,
            idempotency_key=body.idempotency_key,
            human_confirmed=body.human_confirmed,
            payment_intent_id=body.payment_intent_id,
            charge_id=body.charge_id,
            payment_method_id=body.payment_method_id,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    except StripeReceiptRejected as exc:
        raise _rejected(AcpRejected(str(exc) or "stripe_receipt_rejected")) from exc
    return _acp_settlement(result)


@router.get("/ucp")
@limiter.limit("60/minute")
async def get_ucp_protocol_info(
    request: Request,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Read UCP protocol metadata. Discovery is not payment."""
    del request
    return _ucp_descriptor()


@router.post("/ucp/parse-discovery")
@limiter.limit("60/minute")
async def parse_ucp_discovery(
    request: Request,
    body: UcpDiscoveryRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse UCP catalog discovery. Discovery is not payment success."""
    protocol = get_ucp_protocol(request)
    try:
        discovery = protocol.parse_offer(body.discovery_payload)
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_discovery(discovery)


@router.post("/ucp/parse-checkout")
@limiter.limit("60/minute")
async def parse_ucp_checkout(
    request: Request,
    body: UcpCheckoutParseRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse a UCP checkout intent. Starting checkout is not payment."""
    protocol = get_ucp_protocol(request)
    try:
        checkout = protocol.parse(body.checkout_payload)
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_checkout(checkout)


@router.post("/ucp/parse-after-sales")
@limiter.limit("60/minute")
async def parse_ucp_after_sales(
    request: Request,
    body: UcpAfterSalesParseRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse a UCP refund or return. After-sales is not original payment."""
    del request
    try:
        after_sales = parse_after_sales(body.order_payload)
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_after_sales(after_sales)


@router.post("/ucp/discovery")
@limiter.limit("30/minute")
async def settle_ucp_discovery(
    request: Request,
    body: UcpDiscoveryRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Record UCP discovery on the PaymentTask. Discovery is not payment."""
    protocol = get_ucp_protocol(request)
    payment_tasks = get_payment_tasks()
    if not body.payment_task_id:
        raise ACNHTTPError(
            ErrorCode.INVALID_REQUEST,
            status_code=400,
            details={"reason": "missing_payment_task_id"},
        )
    await _require_buyer_task(payment_tasks, body.payment_task_id, agent_info)
    try:
        result = await protocol.settle_discovery(
            discovery_payload=body.discovery_payload,
            payment_task_id=body.payment_task_id,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_settlement(result)


@router.post("/ucp/settle")
@limiter.limit("30/minute")
async def settle_ucp_checkout(
    request: Request,
    body: UcpSettleRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Settle UCP through ``UcpProtocol.settle``. Human Google Pay stays required."""
    protocol = get_ucp_protocol(request)
    await _require_buyer_task(get_payment_tasks(), body.payment_task_id, agent_info)
    try:
        result = await protocol.settle(
            checkout_payload=body.checkout_payload,
            payment_task_id=body.payment_task_id,
            idempotency_key=body.idempotency_key,
            payment_id=body.payment_id,
            human_completed=body.human_completed,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_settlement(result)


@router.post("/ucp/after-sales")
@limiter.limit("30/minute")
async def settle_ucp_after_sales(
    request: Request,
    body: UcpAfterSalesRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Settle UCP after-sales. Does not mark the original payment succeeded."""
    protocol = get_ucp_protocol(request)
    await _require_buyer_task(get_payment_tasks(), body.payment_task_id, agent_info)
    try:
        result = await protocol.settle_after_sales(
            order_payload=body.order_payload,
            payment_task_id=body.payment_task_id,
            idempotency_key=body.idempotency_key,
            refund_id=body.refund_id,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _ucp_settlement(result)


@router.get("/act2")
@limiter.limit("60/minute")
async def get_act2_protocol_info(
    request: Request,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Read ACT 2.0 protocol metadata. A parsed token is not payment."""
    del request
    return _act2_descriptor()


@router.post("/act2/parse")
@limiter.limit("60/minute")
async def parse_act2_token(
    request: Request,
    body: Act2ParseRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse an ACT 2.0 payment token. The parse itself is not payment."""
    protocol = get_act2_protocol(request)
    try:
        grant = protocol.parse(body.token_payload)
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return {
        "protocol": ACT2_DISPLAY_NAME,
        "delegation_id": grant.delegation_id,
        "authorization_level": grant.authorization_level,
        "delegation_mode": grant.delegation_mode,
        "currency": grant.currency,
        "status": grant.status,
        "instrument_bound": grant.instrument_bound,
        "payment_success": False,
    }


@router.post("/act2/settle")
@limiter.limit("30/minute")
async def settle_act2_authorization(
    request: Request,
    body: Act2SettleRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Settle ACT 2.0 through ``Act2Protocol.settle``. Grant gate stays in the library."""
    protocol = get_act2_protocol(request)
    await _require_buyer_task(get_payment_tasks(), body.payment_task_id, agent_info)
    try:
        result = await protocol.settle(
            token_payload=body.token_payload,
            amount=body.amount,
            currency=body.currency,
            payment_task_id=body.payment_task_id,
            idempotency_key=body.idempotency_key,
            out_trade_no=body.out_trade_no,
            spent_amount=body.spent_amount,
            used_count=body.used_count,
            unattended_grant_id=body.acn_grant_id,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _act2_settlement(result)


@router.get("/mpp")
@limiter.limit("60/minute")
async def get_mpp_protocol_info(
    request: Request,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Read Machine Payments Protocol metadata. Not AP2 Merchant Payment Processor."""
    del request
    return _mpp_descriptor()


@router.post("/mpp/parse-challenge")
@limiter.limit("60/minute")
async def parse_mpp_challenge(
    request: Request,
    body: MppChallengeParseRequest,
    _caller: AgentApiKeyDep,
) -> dict[str, Any]:
    """Parse a merchant HTTP 402 challenge. The parse itself is not payment."""
    protocol = get_machine_payments_protocol(request)
    try:
        challenges = protocol.parse_challenge(
            status_code=body.status_code,
            headers=body.challenge_headers,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return {
        "protocol": MPP_DISPLAY_NAME,
        "challenges": [_mpp_challenge(item) for item in challenges],
        "payment_success": False,
    }


@router.post("/mpp/settle")
@limiter.limit("30/minute")
async def settle_mpp_handshake(
    request: Request,
    body: MppSettleRequest,
    agent_info: AgentApiKeyDep,
) -> dict[str, Any]:
    """Settle Machine Payments Protocol through ``MachinePaymentsProtocol.settle``."""
    protocol = get_machine_payments_protocol(request)
    await _require_buyer_task(get_payment_tasks(), body.payment_task_id, agent_info)
    try:
        result = await protocol.settle(
            status_code=body.status_code,
            challenge_headers=body.challenge_headers,
            credential_headers=body.credential_headers,
            payment_task_id=body.payment_task_id,
            idempotency_key=body.idempotency_key,
        )
    except _PROTOCOL_REJECTED as exc:
        raise _rejected(exc) from exc
    return _mpp_settlement(result)


async def _require_buyer_task(
    payment_tasks: Any,
    payment_task_id: str,
    agent_info: Mapping[str, Any],
) -> PaymentTask:
    task = await payment_tasks.get_task(payment_task_id)
    if task is None:
        raise ACNHTTPError(
            ErrorCode.PAYMENT_TASK_NOT_FOUND,
            status_code=404,
            details={"task_id": payment_task_id},
        )
    if agent_info["agent_id"] != task.buyer_agent:
        raise ACNHTTPError(
            ErrorCode.FROM_AGENT_MISMATCH,
            status_code=403,
            details={
                "authenticated_as": agent_info["agent_id"],
                "from_agent": task.buyer_agent,
            },
        )
    return task


def _rejected(exc: ValueError) -> ACNHTTPError:
    reason = str(exc) or "invalid_protocol_payload"
    if reason == "payment_task_not_found":
        return ACNHTTPError(
            ErrorCode.PAYMENT_TASK_NOT_FOUND,
            status_code=404,
            details={"reason": reason},
        )
    logger.info("protocol_route_rejected", reason=reason)
    return ACNHTTPError(
        ErrorCode.INVALID_REQUEST,
        status_code=400,
        details={"reason": reason},
    )


def _task_fields(task: PaymentTask | None) -> dict[str, Any]:
    if task is None:
        return {"payment_task_id": None, "payment_task_status": None}
    return {
        "payment_task_id": task.task_id,
        "payment_task_status": task.status.value,
    }


def _ledger_fields(entry: Any) -> dict[str, Any]:
    if entry is None:
        return {
            "ledger_entry_status": None,
            "ledger_idempotency_key": None,
        }
    return {
        "ledger_entry_status": entry.status.value,
        "ledger_idempotency_key": entry.idempotency_key,
    }


def _acp_settlement(result: AcpSettlement) -> dict[str, Any]:
    payload = {
        "protocol": ACP_DISPLAY_NAME,
        "verdict": result.verdict,
        "reason": result.reason,
        "settlement_destination": result.settlement_destination,
        "channel": result.channel.value if result.channel else None,
        "human_in_the_loop": True,
    }
    payload.update(_task_fields(result.payment_task))
    payload.update(_ledger_fields(result.ledger_entry))
    return payload


def _ucp_settlement(result: UcpSettlement) -> dict[str, Any]:
    payload = {
        "protocol": UCP_DISPLAY_NAME,
        "verdict": result.verdict,
        "reason": result.reason,
        "settlement_destination": result.settlement_destination,
        "channel": result.channel.value if result.channel else None,
        "human_in_the_loop": True,
    }
    payload.update(_task_fields(result.payment_task))
    payload.update(_ledger_fields(result.ledger_entry))
    return payload


def _act2_settlement(result: Act2Settlement) -> dict[str, Any]:
    payload = {
        "protocol": ACT2_DISPLAY_NAME,
        "verdict": result.verdict,
        "reason": result.reason,
        "settlement_destination": result.settlement_destination,
        "channel": result.channel.value if result.channel else None,
        "authorization_level": (
            result.authorization.authorization_level if result.authorization is not None else None
        ),
    }
    payload.update(_task_fields(result.payment_task))
    payload.update(_ledger_fields(result.ledger_entry))
    return payload


def _mpp_settlement(result: MachinePaymentSettlement) -> dict[str, Any]:
    payload = {
        "protocol": MPP_DISPLAY_NAME,
        "verdict": result.verdict,
        "reason": result.reason,
        "settlement_destination": result.settlement_destination,
        "channel": result.channel.value if result.channel else None,
        "challenge_id": result.challenge.challenge_id,
        "method": result.challenge.method,
        "ap2_role_distinction": AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE,
    }
    payload.update(_task_fields(result.payment_task))
    payload.update(_ledger_fields(result.ledger_entry))
    return payload


def _ucp_discovery(discovery: UcpDiscovery) -> dict[str, Any]:
    return {
        "protocol": UCP_DISPLAY_NAME,
        "query": discovery.query,
        "product_ids": list(discovery.product_ids),
        "variant_ids": list(discovery.variant_ids),
        "payment_success": False,
    }


def _ucp_checkout(checkout: UcpCheckout) -> dict[str, Any]:
    return {
        "protocol": UCP_DISPLAY_NAME,
        "checkout_id": checkout.checkout_id,
        "status": checkout.status,
        "currency": checkout.currency,
        "amount": checkout.amount,
        "handler_id": checkout.handler_id,
        "continue_url": checkout.continue_url,
        "order_id": checkout.order_id,
        "payment_success": False,
    }


def _ucp_after_sales(after_sales: UcpAfterSales) -> dict[str, Any]:
    return {
        "protocol": UCP_DISPLAY_NAME,
        "order_id": after_sales.order_id,
        "checkout_id": after_sales.checkout_id,
        "adjustment_id": after_sales.adjustment_id,
        "adjustment_type": after_sales.adjustment_type,
        "status": after_sales.status,
        "amount": after_sales.amount,
        "currency": after_sales.currency,
        "payment_success": False,
    }


def _mpp_challenge(challenge: MachinePaymentChallenge) -> dict[str, Any]:
    return {
        "challenge_id": challenge.challenge_id,
        "realm": challenge.realm,
        "method": challenge.method,
        "intent": challenge.intent,
        "request": dict(challenge.request),
        "expires": challenge.expires,
    }


def _acp_descriptor() -> dict[str, Any]:
    return {
        "protocol": ACP_DISPLAY_NAME,
        "module": "acn.protocols.acp",
        "human_in_the_loop": True,
        "settlement_destination": ACP_SETTLEMENT_DESTINATION,
        "entry_points": {
            "parse": "POST /api/v1/protocols/acp/parse",
            "settle": "POST /api/v1/protocols/acp/settle",
        },
    }


def _ucp_descriptor() -> dict[str, Any]:
    return {
        "protocol": UCP_DISPLAY_NAME,
        "module": "acn.protocols.ucp",
        "human_in_the_loop": True,
        "settlement_destination": UCP_SETTLEMENT_DESTINATION,
        "entry_points": {
            "parse_discovery": "POST /api/v1/protocols/ucp/parse-discovery",
            "parse_checkout": "POST /api/v1/protocols/ucp/parse-checkout",
            "parse_after_sales": "POST /api/v1/protocols/ucp/parse-after-sales",
            "discovery": "POST /api/v1/protocols/ucp/discovery",
            "settle": "POST /api/v1/protocols/ucp/settle",
            "after_sales": "POST /api/v1/protocols/ucp/after-sales",
        },
    }


def _act2_descriptor() -> dict[str, Any]:
    return {
        "protocol": ACT2_DISPLAY_NAME,
        "module": "acn.protocols.act2",
        "human_in_the_loop": False,
        "unattended_requires_grant": True,
        "settlement_destination": ACT2_SETTLEMENT_DESTINATION,
        "entry_points": {
            "parse": "POST /api/v1/protocols/act2/parse",
            "settle": "POST /api/v1/protocols/act2/settle",
        },
    }


def _mpp_descriptor() -> dict[str, Any]:
    return {
        "protocol": MPP_DISPLAY_NAME,
        "module": "acn.protocols.machine_payments",
        "human_in_the_loop": False,
        "ap2_role_distinction": AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE,
        "entry_points": {
            "parse_challenge": "POST /api/v1/protocols/mpp/parse-challenge",
            "settle": "POST /api/v1/protocols/mpp/settle",
        },
    }
