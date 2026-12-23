"""Create-subnet response advertises the registered gateway paths."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from acn.api import app
from acn.routes.dependencies import get_agent_service, get_subnet_service


def _wire() -> None:
    agent_svc = AsyncMock()
    target = MagicMock()
    target.agent_id = "agent-target"
    target.name = "Target"
    target.subnet_ids = []

    async def _by_api_key(key: str):
        return {"owner-key": target}.get(key)

    agent_svc.get_agent_by_api_key = AsyncMock(side_effect=_by_api_key)
    agent_svc.join_subnet = AsyncMock(return_value=None)

    subnet = MagicMock()
    subnet.slug = "subnet-explicit-test-001"
    subnet.owner = "agent-target"
    subnet.is_private = False
    subnet.join_policy = "open"

    subnet_svc = AsyncMock()
    subnet_svc.create_subnet = AsyncMock(return_value=subnet)
    subnet_svc.delete_subnet = AsyncMock(return_value=True)

    app.dependency_overrides[get_agent_service] = lambda: agent_svc
    app.dependency_overrides[get_subnet_service] = lambda: subnet_svc


def test_create_subnet_returns_registered_gateway_urls():
    _wire()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/subnets",
                headers={"Authorization": "Bearer owner-key"},
                json={"name": "Demo Subnet", "slug": "subnet-explicit-test-001"},
            )
    finally:
        app.dependency_overrides.pop(get_agent_service, None)
        app.dependency_overrides.pop(get_subnet_service, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gateway_ws_url"].endswith(
        "/gateway/connect/subnet-explicit-test-001/{agent_id}"
    )
    assert body["gateway_a2a_url"].endswith(
        "/gateway/a2a/subnet-explicit-test-001/{agent_id}"
    )
    assert "/gateway/ws/" not in body["gateway_ws_url"]
