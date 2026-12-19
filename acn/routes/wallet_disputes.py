"""HTTP entry for closing a wallet-layer dispute.

Open and read currently have no public HTTP surface: reconciliation
opens disputes internally, and the ledger row is the authority.
This close route uses the same internal-token gate as other
operator payment writes. It books the stored channel result through
``WalletDisputeService.close_dispute`` and does not invent a new
money policy. ACN books and issues instructions; it does not hold
coins.
"""

from __future__ import annotations

import structlog  # type: ignore[import-untyped]
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from ..core.errors import ACN_DEFAULT_RESPONSES, ACNHTTPError, ErrorCode
from ..services.wallet_dispute import (
    WalletDisputeError,
    WalletDisputeRecord,
    WalletDisputeService,
)
from .dependencies import InternalTokenDep, limiter

router = APIRouter(
    prefix="/api/v1/wallet-disputes",
    tags=["wallet-disputes"],
    responses=ACN_DEFAULT_RESPONSES,
)
logger = structlog.get_logger()


def get_wallet_dispute_service(request: Request) -> WalletDisputeService:
    """Return the lifespan-wired wallet dispute service."""
    value = getattr(request.app.state, "wallet_dispute_service", None)
    if not isinstance(value, WalletDisputeService):
        raise RuntimeError("wallet_dispute_service not initialized")
    return value


class CloseWalletDisputeRequest(BaseModel):
    reported_outcome: str = Field(..., min_length=1, max_length=256)
    funds_reversed: bool
    payment_task_id: str | None = Field(default=None, max_length=128)


def _closed_payload(record: WalletDisputeRecord) -> dict[str, object]:
    return record.model_dump(mode="json")


@router.post("/{entry_id}/close")
@limiter.limit("30/minute")
async def close_wallet_dispute(
    request: Request,
    entry_id: str,
    body: CloseWalletDisputeRequest,
    _: InternalTokenDep,
) -> dict[str, object]:
    """Close the open wallet dispute on one ledger entry.

    Auth: ``X-Internal-Token``. The channel result is booked from the
    dispute already stored on the ledger row.
    """
    service = get_wallet_dispute_service(request)
    try:
        closed = await service.close_dispute(
            body.payment_task_id,
            reported_outcome=body.reported_outcome,
            funds_reversed=body.funds_reversed,
            entry_id=entry_id,
        )
    except WalletDisputeError as exc:
        message = str(exc)
        status = 404 if "not found" in message else 409
        raise ACNHTTPError(
            ErrorCode.INVALID_REQUEST,
            status_code=status,
            message=message,
            details={"entry_id": entry_id, "reason": message},
        ) from exc
    logger.info(
        "wallet_dispute_close_http",
        entry_id=entry_id,
        dispute_id=closed.dispute_id,
        status=closed.status,
    )
    return _closed_payload(closed)
