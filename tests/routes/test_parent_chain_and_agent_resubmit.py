"""Create returns a client error for a bad parent chain, and agent create keeps the resubmit cap."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task import Task
from acn.routes.dependencies import get_agent_service
from acn.routes.tasks import get_task_service
from acn.services.task_service import TaskService

_API_KEY = "acn_key_creator"
_AGENT_ID = "agent-creator"

_BODY: dict[str, Any] = {
    "title": "Child task",
    "description": "A sufficiently long description for parent-chain tests.",
    "deadline_hours": 24,
    "reward": "0",
}


class _Tasks:
    def __init__(self, tasks: dict[str, Task]) -> None:
        self.tasks = tasks

    async def find_by_id(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    async def save(self, task: Task, *, session: object | None = None) -> None:
        self.tasks[task.task_id] = task


def _task(task_id: str, parent_task_id: str | None) -> Task:
    return Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title=task_id,
        description="Existing parent task",
        parent_task_id=parent_task_id,
    )


def _agent_service() -> object:
    class _Agents:
        async def get_agent_by_api_key(self, key: str) -> object | None:
            if key != _API_KEY:
                return None
            agent = type("Agent", (), {})()
            agent.agent_id = _AGENT_ID
            agent.name = "Creator"
            agent.wallet_address = None
            return agent

        async def get_agent(self, agent_id: str) -> object | None:
            if agent_id != _AGENT_ID:
                return None
            return await self.get_agent_by_api_key(_API_KEY)

        async def touch_alive(self, agent_id: str) -> None:
            return None

    return _Agents()


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_task_service, None)
    app.dependency_overrides.pop(get_agent_service, None)


def _wire(tasks: dict[str, Task]) -> _Tasks:
    repo = _Tasks(tasks)
    app.dependency_overrides[get_task_service] = lambda: TaskService(repository=repo)
    app.dependency_overrides[get_agent_service] = _agent_service
    return repo


def _post(path: str, body: dict[str, Any]) -> object:
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.post(path, headers={"Authorization": f"Bearer {_API_KEY}"}, json=body)


def test_cyclic_parent_chain_returns_client_error() -> None:
    repo = _wire({"a": _task("a", "b"), "b": _task("b", "a")})
    response = _post("/api/v1/tasks", {**_BODY, "parent_task_id": "a"})
    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == "validation_failed"
    assert response.json()["details"]["reason"] == "invalid_parent_link"
    assert set(repo.tasks) == {"a", "b"}


def test_broken_parent_chain_returns_client_error() -> None:
    repo = _wire({"a": _task("a", "missing-grandparent")})
    response = _post("/api/v1/tasks", {**_BODY, "parent_task_id": "a"})
    assert response.status_code == 404, response.text
    assert response.json()["error_code"] == "task_not_found"
    assert set(repo.tasks) == {"a"}


def test_agent_create_passes_max_resubmit_attempts() -> None:
    repo = _wire({})
    response = _post("/api/v1/tasks/agent/create", {**_BODY, "max_resubmit_attempts": 2})
    assert response.status_code == 200, response.text
    assert response.json()["max_resubmit_attempts"] == 2
    stored = next(iter(repo.tasks.values()))
    assert stored.max_resubmit_attempts == 2
