"""Agent submit maps seat and escrow conflicts to 409, like the user route."""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task import Task, TaskStatus
from acn.routes import dependencies, tasks
from acn.routes.dependencies import verify_agent_api_key
from acn.services.task_service import EscrowSubmitFailed, TaskStatusConflict


def _task() -> Task:
    return Task(
        task_id="task-001",
        creator_type="human",
        creator_id="creator-001",
        creator_name="Alice",
        title="Submit",
        description="Submit",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.IN_PROGRESS,
        assignee_id="agent-1",
        assignee_name="Solver",
        assignee_type="agent",
        metadata={"assignment_id": "asg-1"},
    )


def _wire(monkeypatch, service: AsyncMock) -> TestClient:
    app.dependency_overrides[verify_agent_api_key] = lambda: {
        "agent_id": "agent-1",
        "name": "Solver",
    }
    app.dependency_overrides[tasks.get_task_service] = lambda: service
    monkeypatch.setattr(dependencies.limiter, "enabled", False)
    return TestClient(app)


def test_agent_submit_status_conflict_is_409(monkeypatch) -> None:
    service = AsyncMock()
    service.get_task.return_value = _task()
    service.submit_task.side_effect = TaskStatusConflict(
        "task-001", "in_progress", "submitted"
    )
    client = _wire(monkeypatch, service)
    try:
        response = client.post(
            "/api/v1/tasks/agent/task-001/submit",
            json={"submission": "draft"},
        )
        assert response.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_agent_submit_escrow_failure_is_409(monkeypatch) -> None:
    service = AsyncMock()
    service.get_task.return_value = _task()
    service.submit_task.side_effect = EscrowSubmitFailed(
        "task-001", "invalid_transition"
    )
    client = _wire(monkeypatch, service)
    try:
        response = client.post(
            "/api/v1/tasks/agent/task-001/submit",
            json={"submission": "draft"},
        )
        assert response.status_code == 409
    finally:
        app.dependency_overrides.clear()
