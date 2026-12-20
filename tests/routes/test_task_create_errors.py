"""Create-task route maps missing parents and illegal amounts to 4xx."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task_tree import TaskTreeError
from acn.routes.dependencies import get_agent_service
from acn.routes.tasks import get_task_service
from acn.services import TaskNotFoundException

_API_KEY = "acn_key_creator"
_AGENT_ID = "agent-creator"

_BODY: dict[str, Any] = {
    "title": "Create error mapping",
    "description": "A sufficiently long description for create error tests.",
    "deadline_hours": 24,
    "reward": "0",
}


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_API_KEY}"}


def _agent_service() -> AsyncMock:
    svc = AsyncMock()
    agent = MagicMock()
    agent.agent_id = _AGENT_ID
    agent.name = "Creator"
    agent.wallet_address = None

    async def _by_api_key(key: str):
        if key == _API_KEY:
            return agent
        return None

    async def _get_agent(agent_id: str):
        if agent_id == _AGENT_ID:
            return agent
        return None

    svc.get_agent_by_api_key = AsyncMock(side_effect=_by_api_key)
    svc.get_agent = AsyncMock(side_effect=_get_agent)
    return svc


def _wire(task_svc: AsyncMock) -> None:
    app.dependency_overrides[get_task_service] = lambda: task_svc
    app.dependency_overrides[get_agent_service] = lambda: _agent_service()


def test_missing_parent_returns_404() -> None:
    task_svc = AsyncMock()
    task_svc.get_task = AsyncMock(side_effect=TaskNotFoundException("missing"))
    _wire(task_svc)
    body = {**_BODY, "parent_task_id": "missing-parent"}
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks", headers=_auth(), json=body)
    assert response.status_code == 404, response.text
    assert response.json()["error_code"] == "task_not_found"
    task_svc.create_task.assert_not_called()


def test_scientific_reward_returns_422() -> None:
    task_svc = AsyncMock()
    _wire(task_svc)
    body = {**_BODY, "reward": "1e-63"}
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks", headers=_auth(), json=body)
    assert response.status_code == 422, response.text
    task_svc.create_task.assert_not_called()


def test_parent_cycle_returns_422() -> None:
    task_svc = AsyncMock()
    parent = MagicMock()
    parent.task_id = "parent-1"
    parent.subnet_slug = None
    task_svc.get_task = AsyncMock(return_value=parent)
    task_svc.create_task = AsyncMock(
        side_effect=TaskTreeError("parent link would cycle")
    )
    _wire(task_svc)
    body = {**_BODY, "parent_task_id": "parent-1"}
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks", headers=_auth(), json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == "validation_failed"


def test_service_missing_parent_returns_404() -> None:
    task_svc = AsyncMock()
    parent = MagicMock()
    parent.task_id = "parent-1"
    parent.subnet_slug = None
    task_svc.get_task = AsyncMock(return_value=parent)
    task_svc.create_task = AsyncMock(
        side_effect=TaskNotFoundException("parent missing-parent does not exist")
    )
    _wire(task_svc)
    body = {**_BODY, "parent_task_id": "parent-1"}
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks", headers=_auth(), json=body)
    assert response.status_code == 404, response.text
    assert response.json()["error_code"] == "task_not_found"
