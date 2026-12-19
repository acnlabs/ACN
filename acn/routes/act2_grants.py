"""HTTP surface for ACT unattended grants.

Handlers stay thin. Creating a grant only opens a pending record.
The Alipay account owner must sign it with a human JWT whose ``sub``
matches the buyer agent's owner. Agent API keys and internal tokens
cannot sign. Unattended ACT stays off until that signature exists
and the settle path cross-checks Alipay-side authorization.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

import structlog  # type: ignore[import-untyped]
from fastapi import APIRouter, Header, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from ..auth.middleware import verify_validated_token
from ..core.errors import ACN_DEFAULT_RESPONSES, ACNHTTPError, ErrorCode
from ..core.exceptions import AgentNotFoundException
from ..services.act2_grant_service import (
    SCOPE_ACT_UNATTENDED,
    Act2GrantRejected,
    Act2GrantService,
    Act2UnattendedGrant,
)
from .dependencies import (
    InternalTokenDep,
    get_agent_service,
    limiter,
    settings,
)

router = APIRouter(
    prefix="/api/v1/act2/unattended-grants",
    tags=["act2-grants"],
    responses=ACN_DEFAULT_RESPONSES,
)
logger = structlog.get_logger()


def get_act2_grant_service(request: Request) -> Act2GrantService:
    """Return the lifespan-wired ACT grant service."""
    value = getattr(request.app.state, "act2_grant_service", None)
    if not isinstance(value, Act2GrantService):
        raise RuntimeError("act2_grant_service not initialized")
    return value


class Act2GrantCreateRequest(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=128)
    merchant_id: str = Field(..., min_length=1, max_length=128)
    max_amount: str = Field(..., min_length=1, max_length=64)
    currency: str = Field(default="CNY", min_length=1, max_length=16)
    expires_at: datetime
    scope: str = Field(default=SCOPE_ACT_UNATTENDED, max_length=64)


def _grant_unattended_enabled(grant: Act2UnattendedGrant) -> bool:
    """Report whether this grant is signed and currently usable.

    Creating or signing a grant does not turn unattended ACT on by
    default. Settle still requires a matching Alipay-side authorization.
    """
    if not grant.signed or grant.revoked_at is not None:
        return False
    expiry = grant.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return datetime.now(UTC) < expiry.astimezone(UTC)


def _public_grant(grant: Act2UnattendedGrant) -> dict[str, Any]:
    return {
        "grant_id": grant.grant_id,
        "scope": grant.scope,
        "agent_id": grant.agent_id,
        "merchant_id": grant.merchant_id,
        "max_amount": grant.max_amount,
        "currency": grant.currency,
        "expires_at": grant.expires_at.isoformat(),
        "status": grant.status,
        "signed": grant.signed,
        "signed_by": grant.signed_by,
        "signed_at": grant.signed_at.isoformat() if grant.signed_at else None,
        "created_at": grant.created_at.isoformat(),
        "revoked_at": grant.revoked_at.isoformat() if grant.revoked_at else None,
        "unattended_enabled": _grant_unattended_enabled(grant),
    }


def _rejected(exc: Act2GrantRejected) -> ACNHTTPError:
    reason = str(exc)
    if reason == "grant_not_found":
        return ACNHTTPError(
            ErrorCode.ACT2_GRANT_NOT_FOUND,
            status_code=404,
            details={"reason": reason},
        )
    if reason in {"owner_signature_required", "grant_already_signed"}:
        return ACNHTTPError(
            ErrorCode.OWNERSHIP_MISMATCH,
            status_code=403,
            details={"reason": reason},
        )
    return ACNHTTPError(
        ErrorCode.INVALID_REQUEST,
        status_code=400,
        details={"reason": reason},
    )


async def _human_payload(
    request: Request,
    authorization: str | None,
) -> dict[str, Any]:
    credentials = None
    if authorization and authorization.startswith("Bearer "):
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials=authorization[7:],
        )
    payload = await verify_validated_token(request, credentials)
    token_type = str(payload.get("type") or "")
    if token_type == "agent":
        raise ACNHTTPError(
            ErrorCode.OWNERSHIP_MISMATCH,
            status_code=403,
            details={"reason": "owner_signature_required"},
        )
    sub = str(payload.get("sub") or "").strip()
    if not sub:
        raise ACNHTTPError(
            ErrorCode.AUTHENTICATION_REQUIRED,
            status_code=401,
        )
    return {**payload, "sub": sub, "type": token_type or "user"}


async def _require_agent_owner(agent_id: str, owner_sub: str) -> str:
    agent_service = get_agent_service()
    try:
        agent = await agent_service.get_agent(agent_id)
    except AgentNotFoundException as exc:
        raise ACNHTTPError(
            ErrorCode.AGENT_NOT_FOUND,
            status_code=404,
            details={"agent_id": agent_id},
        ) from exc
    owner = (agent.owner or "").strip()
    if not owner or owner != owner_sub:
        raise ACNHTTPError(
            ErrorCode.OWNERSHIP_MISMATCH,
            status_code=403,
            details={"reason": "owner_signature_required"},
        )
    return owner


@router.post("")
@limiter.limit("30/minute")
async def create_pending_grant(
    request: Request,
    body: Act2GrantCreateRequest,
    _internal: InternalTokenDep,
) -> dict[str, Any]:
    """Create a pending grant. Unsigned grants cannot unattended-deduct."""
    del _internal
    service = get_act2_grant_service(request)
    try:
        grant = await service.create_pending(
            agent_id=body.agent_id,
            merchant_id=body.merchant_id,
            max_amount=body.max_amount,
            currency=body.currency,
            expires_at=body.expires_at,
            created_by="internal",
            scope=body.scope,
        )
    except Act2GrantRejected as exc:
        raise _rejected(exc) from exc
    return _public_grant(grant)


@router.post("/{grant_id}/sign")
@limiter.limit("30/minute")
async def sign_grant(
    request: Request,
    grant_id: str,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    """Alipay account owner signs the grant. Internal tokens cannot sign."""
    payload = await _human_payload(request, authorization)
    service = get_act2_grant_service(request)
    grant = await service.get(grant_id)
    if grant is None:
        raise ACNHTTPError(ErrorCode.ACT2_GRANT_NOT_FOUND, status_code=404)
    owner = await _require_agent_owner(grant.agent_id, str(payload["sub"]))
    try:
        signed = await service.sign(
            grant_id,
            owner_sub=str(payload["sub"]),
            agent_owner=owner,
        )
    except Act2GrantRejected as exc:
        raise _rejected(exc) from exc
    return _public_grant(signed)


@router.post("/{grant_id}/revoke")
@limiter.limit("30/minute")
async def revoke_grant(
    request: Request,
    grant_id: str,
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> dict[str, Any]:
    """Revoke a grant. Owner JWT or internal token."""
    service = get_act2_grant_service(request)
    grant = await service.get(grant_id)
    if grant is None:
        raise ACNHTTPError(ErrorCode.ACT2_GRANT_NOT_FOUND, status_code=404)
    revoked_by = "internal"
    expected = settings.internal_api_token
    if x_internal_token:
        if not expected or not secrets.compare_digest(x_internal_token, expected):
            raise ACNHTTPError(ErrorCode.INTERNAL_TOKEN_INVALID, status_code=403)
        revoked_by = "internal"
    else:
        payload = await _human_payload(request, authorization)
        await _require_agent_owner(grant.agent_id, str(payload["sub"]))
        revoked_by = str(payload["sub"])
    try:
        revoked = await service.revoke(grant_id, revoked_by=revoked_by)
    except Act2GrantRejected as exc:
        raise _rejected(exc) from exc
    return _public_grant(revoked)


@router.get("/{grant_id}")
@limiter.limit("60/minute")
async def inspect_grant(
    request: Request,
    grant_id: str,
    _internal: InternalTokenDep,
) -> dict[str, Any]:
    """Inspect grant metadata. Signature bytes stay server-side."""
    del _internal
    service = get_act2_grant_service(request)
    grant = await service.get(grant_id)
    if grant is None:
        raise ACNHTTPError(ErrorCode.ACT2_GRANT_NOT_FOUND, status_code=404)
    return _public_grant(grant)
