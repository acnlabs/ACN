"""HTTP close entry for wallet disputes on ledger rows."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.core.errors import ACNHTTPError
from acn.protocols.ap2.core import PaymentTaskManager
from acn.routes import wallet_disputes
from acn.routes.dependencies import limiter
from acn.services.wallet_dispute import wallet_dispute_service_for_manager
from tests.services._ledger_fakes import InMemoryLedgerRepository

_INTERNAL = "test-internal-token-must-be-at-least-32-characters-long"


def _app(service: object) -> FastAPI:
    app = FastAPI()
    app.state.wallet_dispute_service = service
    app.include_router(wallet_disputes.router)

    @app.exception_handler(ACNHTTPError)
    async def _handle(_request: Request, exc: ACNHTTPError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error_code": str(exc.code),
                "message": exc.message,
                "details": exc.details,
                "request_id": "test",
            },
        )

    return app


async def _opened_service() -> object:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    repo = InMemoryLedgerRepository()
    await repo.insert(
        LedgerEntry(
            idempotency_key="le-http-close",
            channel=LedgerChannel.STRIPE,
            direction=LedgerDirection.DEBIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
        )
    )
    service = wallet_dispute_service_for_manager(manager, ledger=repo)
    await service.open_dispute("le-http-close", "stripe", "amount_mismatch")
    return service


@pytest.fixture
def dispute_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    limiter.enabled = False
    service = asyncio.run(_opened_service())
    monkeypatch.setattr(
        "acn.routes.dependencies.settings.internal_api_token",
        _INTERNAL,
    )
    return TestClient(_app(service))


def test_close_requires_internal_token(dispute_client: TestClient) -> None:
    missing = dispute_client.post(
        "/api/v1/wallet-disputes/le-http-close/close",
        json={"reported_outcome": "refunded", "funds_reversed": True},
    )
    assert missing.status_code == 422


def test_close_wallet_dispute_http_books_channel_result(
    dispute_client: TestClient,
) -> None:
    closed = dispute_client.post(
        "/api/v1/wallet-disputes/le-http-close/close",
        headers={"X-Internal-Token": _INTERNAL},
        json={"reported_outcome": "refunded", "funds_reversed": True},
    )
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["status"] == "closed"
    assert body["channel_result"]["disposition"] == "channel_refund"
    assert body["channel_result"]["returned_to_escrow_account"] is False

    again = dispute_client.post(
        "/api/v1/wallet-disputes/le-http-close/close",
        headers={"X-Internal-Token": _INTERNAL},
        json={"reported_outcome": "refunded", "funds_reversed": True},
    )
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "closed"
    assert again.json()["channel_result"]["reported_outcome"] == "refunded"

    conflict = dispute_client.post(
        "/api/v1/wallet-disputes/le-http-close/close",
        headers={"X-Internal-Token": _INTERNAL},
        json={"reported_outcome": "not_refunded", "funds_reversed": False},
    )
    assert conflict.status_code == 409
