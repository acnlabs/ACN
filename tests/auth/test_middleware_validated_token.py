"""``verify_validated_token`` always validates, including in DEV_MODE.

DEV_MODE selects the local HS256 human-JWT validator. Production still
delegates to ``verify_token`` so Auth0 verification is unchanged.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.security import HTTPAuthorizationCredentials

from acn.auth import middleware as mw
from acn.core.errors import ACNHTTPError


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _stub_request() -> MagicMock:
    request = MagicMock(name="Request")
    request.client = None
    request.url.path = "/api/v1/act2/unattended-grants/x/sign"
    request.method = "POST"
    return request


@pytest.mark.asyncio
async def test_dev_mode_accepts_minted_local_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = MagicMock()
    fake_settings.dev_mode = True
    monkeypatch.setattr(mw, "_get_settings", lambda: fake_settings)

    token = mw.mint_dev_human_jwt("auth0|alipay-owner")
    payload = await mw.verify_validated_token(_stub_request(), _bearer(token))

    assert payload["sub"] == "auth0|alipay-owner"
    assert payload.get("type") == "user"


@pytest.mark.asyncio
async def test_dev_mode_rejects_raw_bearer_string(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = MagicMock()
    fake_settings.dev_mode = True
    monkeypatch.setattr(mw, "_get_settings", lambda: fake_settings)

    with pytest.raises(ACNHTTPError) as exc_info:
        await mw.verify_validated_token(
            _stub_request(),
            _bearer("auth0|alipay-owner"),
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_production_delegates_to_verify_token(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = MagicMock()
    fake_settings.dev_mode = False
    monkeypatch.setattr(mw, "_get_settings", lambda: fake_settings)

    expected = {"sub": "auth0|prod-user", "type": "user"}
    verify = AsyncMock(return_value=expected)
    monkeypatch.setattr(mw, "verify_token", verify)

    credentials = _bearer("prod-jwt")
    payload = await mw.verify_validated_token(_stub_request(), credentials)

    assert payload == expected
    verify.assert_awaited_once()
