"""Regression tests: ``dev_mode`` must resolve ``acn_*`` API keys to the
owning agent's UUID (not return the raw token as ``sub``).

The shared dev-mode short-circuit in ``acn.auth.middleware`` used to set
``sub = credentials.credentials`` unconditionally. That made downstream
ACL checks — every one of which compares against the agent's UUID
(subnet membership, task ownership, ...) — trivially fail with the
literal ``acn_…`` string treated as the agent id. This was the same
class of bug fixed in ``acn/routes/tasks.py::require_task_write_auth``
during PR #41; this test file pins the matching fix for the three
middleware helpers (``verify_token``, ``require_internal_or_permission``,
``get_subject``) so future refactors can't silently regress them.

We don't go through the HTTP layer here: dev_mode is short-circuit
synchronous, the helpers expose Python-native signatures, and the only
external dependency (``get_agent_service``) is monkeypatched. This keeps
the tests fast and isolated from FastAPI routing/Auth0 wiring.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.security import HTTPAuthorizationCredentials

from acn.auth import middleware as mw
from acn.core.entities import Agent


def _make_agent(agent_id: str = "agent-uuid-abc") -> Agent:
    """Minimal agent for ``get_agent_by_api_key`` to return."""
    return Agent(
        agent_id=agent_id,
        owner="owner-1",
        name="Test Agent",
        endpoint="https://agent.example.com",
        description="x",
        tags=[],
        subnet_ids=[],
        metadata={},
    )


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _stub_request() -> MagicMock:
    """The dev_mode path doesn't touch ``request`` — just give it
    something so the signature is satisfied."""
    return MagicMock(name="Request")


@pytest.fixture(autouse=True)
def _force_dev_mode(monkeypatch):
    """Tests in this file are *about* the dev_mode branch; pin it on
    regardless of env state."""
    fake_settings = MagicMock()
    fake_settings.dev_mode = True
    fake_settings.internal_api_token = "x" * 32  # placate prod path checks
    monkeypatch.setattr(mw, "_get_settings", lambda: fake_settings)
    return fake_settings


def _patch_agent_service(monkeypatch, *, returns: Agent | None, raises: Exception | None = None):
    """Install a fake ``get_agent_service`` in the same module the
    middleware lazy-imports from."""
    service = MagicMock()
    if raises is not None:
        service.get_agent_by_api_key = AsyncMock(side_effect=raises)
    else:
        service.get_agent_by_api_key = AsyncMock(return_value=returns)

    from acn.routes import dependencies as deps

    monkeypatch.setattr(deps, "get_agent_service", lambda: service)
    return service


# ---------------------------------------------------------------------------
# Helper: _resolve_agent_id_from_api_key
# ---------------------------------------------------------------------------


class TestResolveAgentIdFromApiKey:
    @pytest.mark.asyncio
    async def test_returns_none_for_none_token(self):
        assert await mw._resolve_agent_id_from_api_key(None) is None

    @pytest.mark.asyncio
    async def test_returns_none_for_empty_token(self):
        assert await mw._resolve_agent_id_from_api_key("") is None

    @pytest.mark.asyncio
    async def test_returns_none_for_non_api_key(self):
        # JWT-shaped tokens, dev stubs, etc. must short-circuit *before*
        # we hit the agent service — agent keys are uniquely prefixed.
        assert await mw._resolve_agent_id_from_api_key("eyJhbGciOi…") is None

    @pytest.mark.asyncio
    async def test_returns_agent_id_for_valid_api_key(self, monkeypatch):
        service = _patch_agent_service(monkeypatch, returns=_make_agent("agent-xyz"))

        resolved = await mw._resolve_agent_id_from_api_key("acn_real-key")

        assert resolved == "agent-xyz"
        service.get_agent_by_api_key.assert_awaited_once_with("acn_real-key")

    @pytest.mark.asyncio
    async def test_returns_none_when_agent_not_found(self, monkeypatch):
        _patch_agent_service(monkeypatch, returns=None)
        assert await mw._resolve_agent_id_from_api_key("acn_unknown") is None

    @pytest.mark.asyncio
    async def test_returns_none_when_service_uninitialised(self, monkeypatch):
        # ``get_agent_service`` raises ``RuntimeError`` at app boot before
        # ``initialize_services`` runs. The resolver must swallow it —
        # the dev-mode caller falls back to legacy behaviour.
        from acn.routes import dependencies as deps

        def _raise():
            raise RuntimeError("AgentService not initialized")

        monkeypatch.setattr(deps, "get_agent_service", _raise)
        assert await mw._resolve_agent_id_from_api_key("acn_anything") is None

    @pytest.mark.asyncio
    async def test_returns_none_when_lookup_raises(self, monkeypatch):
        _patch_agent_service(monkeypatch, returns=None, raises=RuntimeError("db down"))
        assert await mw._resolve_agent_id_from_api_key("acn_anything") is None


# ---------------------------------------------------------------------------
# verify_token
# ---------------------------------------------------------------------------


class TestVerifyTokenDevMode:
    @pytest.mark.asyncio
    async def test_acn_key_resolves_to_agent_id(self, monkeypatch):
        _patch_agent_service(monkeypatch, returns=_make_agent("agent-1"))

        payload = await mw.verify_token(_stub_request(), _bearer("acn_valid"))

        assert payload["sub"] == "agent-1"
        assert payload.get("type") == "agent"
        assert set(payload["permissions"]) >= {"acn:read", "acn:write", "acn:admin"}

    @pytest.mark.asyncio
    async def test_acn_key_unknown_agent_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        _patch_agent_service(monkeypatch, returns=None)

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.verify_token(_stub_request(), _bearer("acn_orphan"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raw_bearer_string_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        service = _patch_agent_service(monkeypatch, returns=_make_agent("should-not-be-returned"))

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.verify_token(_stub_request(), _bearer("dev-stub-token"))
        assert exc_info.value.status_code == 401
        service.get_agent_by_api_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_minted_local_jwt_is_accepted(self):
        token = mw.mint_dev_human_jwt("auth0|dev-owner")
        payload = await mw.verify_token(_stub_request(), _bearer(token))
        assert payload["sub"] == "auth0|dev-owner"
        assert payload.get("type") == "user"
        assert "acn:write" in payload.get("permissions", [])

    @pytest.mark.asyncio
    async def test_no_credentials_are_rejected(self):
        from acn.core.errors import ACNHTTPError

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.verify_token(_stub_request(), None)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_service_unavailable_rejects_unresolved_api_key(self, monkeypatch):
        from acn.core.errors import ACNHTTPError
        from acn.routes import dependencies as deps

        def _raise():
            raise RuntimeError("AgentService not initialized")

        monkeypatch.setattr(deps, "get_agent_service", _raise)

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.verify_token(_stub_request(), _bearer("acn_pre_boot"))
        assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# require_internal_or_permission
# ---------------------------------------------------------------------------


class TestRequireInternalOrPermissionDevMode:
    @pytest.mark.asyncio
    async def test_acn_key_resolves_to_agent_id(self, monkeypatch):
        _patch_agent_service(monkeypatch, returns=_make_agent("agent-rip-1"))
        checker = mw.require_internal_or_permission("acn:write")

        payload = await checker(_stub_request(), _bearer("acn_xx"), None)

        assert payload["sub"] == "agent-rip-1"
        assert payload.get("type") == "agent"

    @pytest.mark.asyncio
    async def test_acn_key_unknown_agent_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        _patch_agent_service(monkeypatch, returns=None)
        checker = mw.require_internal_or_permission("acn:write")

        with pytest.raises(ACNHTTPError) as exc_info:
            await checker(_stub_request(), _bearer("acn_unknown"), None)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_no_credentials_are_rejected(self):
        from acn.core.errors import ACNHTTPError

        checker = mw.require_internal_or_permission("acn:write")

        with pytest.raises(ACNHTTPError) as exc_info:
            await checker(_stub_request(), None, None)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raw_bearer_string_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        service = _patch_agent_service(monkeypatch, returns=_make_agent("nope"))
        checker = mw.require_internal_or_permission("acn:write")

        with pytest.raises(ACNHTTPError) as exc_info:
            await checker(_stub_request(), _bearer("dev-stub"), None)
        assert exc_info.value.status_code == 401
        service.get_agent_by_api_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_internal_token_still_accepted_in_dev_mode(self):
        checker = mw.require_internal_or_permission("acn:write")
        payload = await checker(_stub_request(), None, "x" * 32)
        assert payload["sub"] == "backend@internal"
        assert payload.get("type") == "internal"


# ---------------------------------------------------------------------------
# get_subject
# ---------------------------------------------------------------------------


class TestGetSubjectDevMode:
    @pytest.mark.asyncio
    async def test_acn_key_returns_agent_id(self, monkeypatch):
        _patch_agent_service(monkeypatch, returns=_make_agent("agent-gs-1"))

        sub = await mw.get_subject(_stub_request(), _bearer("acn_xx"))

        assert sub == "agent-gs-1"

    @pytest.mark.asyncio
    async def test_acn_key_unknown_agent_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        _patch_agent_service(monkeypatch, returns=None)

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.get_subject(_stub_request(), _bearer("acn_unknown"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_no_credentials_are_rejected(self):
        from acn.core.errors import ACNHTTPError

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.get_subject(_stub_request(), None)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raw_bearer_string_is_rejected(self, monkeypatch):
        from acn.core.errors import ACNHTTPError

        service = _patch_agent_service(monkeypatch, returns=_make_agent("nope"))

        with pytest.raises(ACNHTTPError) as exc_info:
            await mw.get_subject(_stub_request(), _bearer("jwt-like-token"))
        assert exc_info.value.status_code == 401
        service.get_agent_by_api_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_minted_local_jwt_returns_sub(self):
        token = mw.mint_dev_human_jwt("auth0|dev-owner")
        sub = await mw.get_subject(_stub_request(), _bearer(token))
        assert sub == "auth0|dev-owner"
