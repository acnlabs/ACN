"""ACT grant mint/sign/revoke routes. Does not mount through acn.api."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakeredis import aioredis as fakeredis_async
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from acn.auth.middleware import mint_dev_human_jwt
from acn.core.errors import ACNHTTPError
from acn.core.exceptions import AgentNotFoundException
from acn.routes import act2_grants
from acn.routes.dependencies import limiter
from acn.services.act2_grant_service import Act2GrantService

_SECRET = "act2-grant-test-secret-must-be-32ch"
_INTERNAL = "test-internal-token-must-be-at-least-32-characters-long"
_OWNER = "auth0|alipay-owner"
_AGENT = "buyer-1"


def _owner_bearer(sub: str = _OWNER) -> dict[str, str]:
    return {"Authorization": f"Bearer {mint_dev_human_jwt(sub)}"}


def _app(grants: Act2GrantService) -> FastAPI:
    app = FastAPI()
    app.state.act2_grant_service = grants
    app.include_router(act2_grants.router)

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


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    limiter.enabled = False
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    grants = Act2GrantService(redis, signing_secret=_SECRET)
    agent = MagicMock()
    agent.agent_id = _AGENT
    agent.owner = _OWNER
    service = AsyncMock()

    async def _get_agent(agent_id: str):
        if agent_id != _AGENT:
            raise AgentNotFoundException(agent_id)
        return agent

    service.get_agent = AsyncMock(side_effect=_get_agent)
    monkeypatch.setattr(act2_grants, "get_agent_service", lambda: service)
    monkeypatch.setattr(
        "acn.routes.dependencies.settings.internal_api_token",
        _INTERNAL,
    )
    monkeypatch.setattr(act2_grants.settings, "internal_api_token", _INTERNAL)
    return TestClient(_app(grants))


def _create_body() -> dict[str, str]:
    expires = datetime.now(UTC) + timedelta(days=2)
    return {
        "agent_id": _AGENT,
        "merchant_id": "seller-1",
        "max_amount": "100.00",
        "currency": "CNY",
        "expires_at": expires.isoformat(),
        "scope": "act.unattended",
    }


def test_create_requires_internal_token(client: TestClient) -> None:
    missing = client.post("/api/v1/act2/unattended-grants", json=_create_body())
    assert missing.status_code == 422


def test_pending_grant_is_unsigned(client: TestClient) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["signed"] is False
    assert body["status"] == "pending_signature"
    assert body["unattended_enabled"] is False

    inspected = client.get(
        f"/api/v1/act2/unattended-grants/{body['grant_id']}",
        headers={"X-Internal-Token": _INTERNAL},
    )
    assert inspected.status_code == 200
    assert inspected.json()["signed"] is False


def test_owner_can_sign_and_internal_cannot(client: TestClient) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]

    internal_sign = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers={"X-Internal-Token": _INTERNAL},
    )
    assert internal_sign.status_code in {401, 403}

    signed = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers=_owner_bearer(),
    )
    assert signed.status_code == 200, signed.text
    assert signed.json()["signed"] is True
    assert signed.json()["signed_by"] == _OWNER
    # The grant itself is signed and currently usable. Unattended ACT
    # still stays off until settle also sees Alipay-side authorization.
    assert signed.json()["unattended_enabled"] is True


def test_wrong_owner_cannot_sign(client: TestClient) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]
    denied = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers=_owner_bearer("auth0|not-the-owner"),
    )
    assert denied.status_code == 403


def test_revoke_blocks_grant(client: TestClient) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]
    client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers=_owner_bearer(),
    )
    revoked = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/revoke",
        headers={"X-Internal-Token": _INTERNAL},
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"
    assert revoked.json()["unattended_enabled"] is False


def test_sign_requires_jwt_verification_when_dev_mode_false(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]

    class _ProdSettings:
        dev_mode = False
        auth0_domain = "https://example.auth0.com"
        auth0_audience = "https://api.example.com"
        human_oidc_providers_json = None
        agent_jwt_issuer = None
        gateway_base_url = "https://api.example.com"
        internal_api_token = _INTERNAL

    async def _no_jwks(_domain: str) -> dict[str, list]:
        return {"keys": []}

    monkeypatch.setattr("acn.auth.middleware._get_settings", lambda: _ProdSettings())
    monkeypatch.setattr("acn.auth.middleware._get_jwks", _no_jwks)
    denied = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers={"Authorization": f"Bearer {_OWNER}"},
    )
    assert denied.status_code in {401, 403}
    assert denied.status_code != 200


def test_sign_rejects_unverified_bearer_when_dev_mode_true(
    client: TestClient,
) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]
    denied = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers={"Authorization": f"Bearer {_OWNER}"},
    )
    assert denied.status_code == 401
    inspected = client.get(
        f"/api/v1/act2/unattended-grants/{grant_id}",
        headers={"X-Internal-Token": _INTERNAL},
    )
    assert inspected.status_code == 200
    assert inspected.json()["signed"] is False


def test_revoke_rejects_unverified_bearer_when_dev_mode_true(
    client: TestClient,
) -> None:
    created = client.post(
        "/api/v1/act2/unattended-grants",
        headers={"X-Internal-Token": _INTERNAL},
        json=_create_body(),
    )
    grant_id = created.json()["grant_id"]
    signed = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/sign",
        headers=_owner_bearer(),
    )
    assert signed.status_code == 200, signed.text
    denied = client.post(
        f"/api/v1/act2/unattended-grants/{grant_id}/revoke",
        headers={"Authorization": f"Bearer {_OWNER}"},
    )
    assert denied.status_code == 401
    inspected = client.get(
        f"/api/v1/act2/unattended-grants/{grant_id}",
        headers={"X-Internal-Token": _INTERNAL},
    )
    assert inspected.status_code == 200
    assert inspected.json()["status"] == "signed"
