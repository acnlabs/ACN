"""Agent submit returns the same 409 conflicts as the user submit route.

A seat-status conflict and an escrow submit failure are caller-visible
conflicts. The user route maps both to HTTP 409. The agent route must
do the same instead of letting them surface as HTTP 500.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task import Task, TaskStatus
from acn.routes import dependencies, tasks
from acn.routes.dependencies import verify_agent_api_key
from acn.services.task_service import EscrowSubmitFailed, TaskStatusConflict

_PATH = "/api/v1/tasks/agent/task-001/submit"


def _task() -> Task:
    return Task(
        task_id="task-001",
        creator_type="human",
        creator_id="creator-001",
        creator_name="Alice",
        title="Submit",
        description="Submit a result",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        assignee_name="Solver",
        assignee_type="agent",
        metadata={"assignment_id": "asg-1"},
    )


def _post(monkeypatch, service: AsyncMock):
    app.dependency_overrides[verify_agent_api_key] = lambda: {
        "agent_id": "agent-1",
        "name": "Solver",
    }
    app.dependency_overrides[tasks.get_task_service] = lambda: service
    monkeypatch.setattr(dependencies.limiter, "enabled", False)
    service.get_task.return_value = _task()
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.post(_PATH, json={"submission": "draft"})


def test_agent_submit_status_conflict_is_409(monkeypatch) -> None:
    conflict = TaskStatusConflict("task-001", "in_progress", "submitted")
    service = AsyncMock()
    service.submit_task.side_effect = conflict

    try:
        response = _post(monkeypatch, service)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error_code"] == "resource_conflict"
    assert body["details"] == {"reason": "task_status_conflict"}
    assert body["message"] == str(conflict)
    service.submit_task.assert_awaited_once()


def test_agent_submit_escrow_failure_is_409(monkeypatch) -> None:
    failure = EscrowSubmitFailed("task-001", "invalid_transition")
    service = AsyncMock()
    service.submit_task.side_effect = failure

    try:
        response = _post(monkeypatch, service)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error_code"] == "resource_conflict"
    assert body["details"] == {"reason": "escrow_submit_failed"}
    assert body["message"] == str(failure)
    service.submit_task.assert_awaited_once()
