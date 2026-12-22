"""HTTP entry for freeing one occupied seat.

These tests call ``POST /api/v1/tasks/{task_id}/seats/free``. The route
delegates to ``TaskService.free_seat``; it does not clear the assignee
itself and it does not release or refund.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task import Participation, ParticipationStatus, Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.core.interfaces.task_repository import ITaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.routes import dependencies, tasks
from acn.services.task_service import TaskService

_TOKEN = "test-token"
_PATH = "/api/v1/tasks/task-001/seats/free"
_MONEY_OUT = ("release", "release_partial", "refund", "refund_v2")


def _task(**overrides) -> Task:
    fields = {
        "task_id": "task-001",
        "creator_type": "human",
        "creator_id": "creator-001",
        "creator_name": "Alice",
        "title": "Occupied seat",
        "description": "Occupied seat",
        "reward": "50",
        "reward_currency": "credits",
        "max_participants": 1,
        "status": TaskStatus.IN_PROGRESS,
        "assignee_id": "agent-old",
        "assignee_name": "Old",
        "assignee_type": "agent",
        "metadata": {"assignment_id": "asg-old"},
    }
    fields.update(overrides)
    return Task(**fields)


def _participation(**overrides) -> Participation:
    fields = {
        "participation_id": "part-001",
        "task_id": "task-001",
        "participant_id": "agent-old",
        "participant_name": "Old",
        "participant_type": "agent",
        "status": ParticipationStatus.ACTIVE,
        "joined_at": datetime(2025, 6, 1),
    }
    fields.update(overrides)
    return Participation(**fields)


def _escrow(*, clear_ok: bool) -> AsyncMock:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="in_progress",
    )
    if clear_ok:
        escrow.clear_assignee.return_value = EscrowDetailResult(
            success=True,
            escrow_id="esc-1",
            status="locked",
        )
    else:
        escrow.clear_assignee.return_value = EscrowDetailResult(
            success=False,
            escrow_id="esc-1",
            error="backend has no endpoint that clears an in_progress assignee",
        )
    escrow.accept_v2.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="in_progress",
    )
    return escrow


def _assert_no_refund(escrow: AsyncMock) -> None:
    for name in _MONEY_OUT:
        getattr(escrow, name).assert_not_awaited()
    called = [
        name
        for name, child in escrow._mock_children.items()
        if getattr(child, "await_count", 0)
    ]
    assert "release" not in called
    assert "release_partial" not in called
    assert not any("refund" in name.lower() for name in called)


def _wire(monkeypatch, *, clear_ok: bool, task: Task | None = None):
    occupied = task or _task()
    escrow = _escrow(clear_ok=clear_ok)
    repo = AsyncMock(spec=ITaskRepository)
    pool = AsyncMock(spec=TaskPool)
    order: list[str] = []

    clear_result = escrow.clear_assignee.return_value

    async def _clear(*_args, **_kwargs):
        order.append("clear")
        return clear_result

    async def _save(*_args, **_kwargs):
        order.append("save")
        return True

    async def _cancel(*_args, **_kwargs):
        order.append("cancel")

    escrow.clear_assignee.side_effect = _clear
    repo.find_by_id.return_value = occupied
    repo.compare_and_save.side_effect = _save
    pool.cancel_participation.side_effect = _cancel
    pool.has_agent_completed.return_value = False
    service = TaskService(repository=repo, task_pool=pool, escrow_client=escrow)

    monkeypatch.setattr(dependencies.settings, "internal_api_token", _TOKEN)
    monkeypatch.setattr(dependencies.limiter, "enabled", False)
    monkeypatch.setitem(app.dependency_overrides, tasks.get_task_service, lambda: service)
    return SimpleNamespace(
        task=occupied,
        escrow=escrow,
        repo=repo,
        pool=pool,
        order=order,
        service=service,
        headers={"X-Internal-Token": _TOKEN},
    )


@pytest.fixture
def client(monkeypatch):
    wired = _wire(monkeypatch, clear_ok=True)
    with TestClient(app) as http:
        yield http, wired


def test_free_seat_route_clears_assignee_before_the_seat_opens(client):
    http, wired = client

    response = http.post(
        _PATH, headers=wired.headers, json={"assignment_id": "asg-old"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "open"
    assert body["assignee_id"] is None
    assert body["assignee_name"] is None
    assert body["assignee_type"] is None
    assert body["reward"] == "50"
    assert body["released_amount"] == "0"
    assert body["status"] != "cancelled"
    exits = body["metadata"]["approved_exits"]
    assert len(exits) == 1
    assert "approved_exit" not in body["metadata"]
    assert wired.order == ["clear", "save"]
    wired.escrow.clear_assignee.assert_awaited_once()
    assert wired.escrow.clear_assignee.await_args.args[0] == "esc-1"
    assert wired.task.can_be_accepted() is True
    _assert_no_refund(wired.escrow)

    accepted, participation_id = asyncio.run(
        wired.service.accept_task(wired.task.task_id, "agent-new", "New")
    )
    assert participation_id is None
    assert accepted.assignee_id == "agent-new"
    assert accepted.status == TaskStatus.IN_PROGRESS
    assert accepted.assignment_is_approved_exit(accepted.live_assignment_id()) is False
    _assert_no_refund(wired.escrow)


def test_free_seat_route_leaves_the_seat_occupied_when_clear_fails(monkeypatch):
    single = _wire(monkeypatch, clear_ok=False)
    multi_task = _task(max_participants=5, status=TaskStatus.OPEN, assignee_id=None)
    participant = _participation()

    with TestClient(app) as http:
        denied = http.post(
            _PATH, headers=single.headers, json={"assignment_id": "asg-old"}
        )

        assert denied.status_code == 409, denied.text
        assert denied.json()["error_code"] == "resource_conflict"
        assert denied.json()["details"]["reason"] == "escrow_clear_failed"
        assert "not cleared" in denied.json()["message"]
        assert single.task.status == TaskStatus.IN_PROGRESS
        assert single.task.assignee_id == "agent-old"
        assert single.task.assignee_name == "Old"
        assert single.order == ["clear"]
        single.repo.compare_and_save.assert_not_awaited()
        single.repo.save.assert_not_awaited()
        single.pool.cancel_participation.assert_not_awaited()
        assert "approved_exits" not in single.task.metadata
        _assert_no_refund(single.escrow)

    multi = _wire(monkeypatch, clear_ok=False, task=multi_task)
    multi.pool.get_participation.return_value = participant
    with TestClient(app) as http:
        denied = http.post(
            _PATH,
            headers=multi.headers,
            json={"participation_id": participant.participation_id, "approved_exit": True},
        )

    assert denied.status_code == 409, denied.text
    assert participant.status == ParticipationStatus.ACTIVE
    assert multi.order == ["clear"]
    multi.pool.cancel_participation.assert_not_awaited()
    multi.repo.record_approved_exit.assert_not_awaited()
    multi.repo.compare_and_save.assert_not_awaited()
    assert multi.task.status == TaskStatus.OPEN
    assert multi.task.status != TaskStatus.CANCELLED
    _assert_no_refund(multi.escrow)


def test_free_seat_route_does_not_release_or_refund(client):
    http, wired = client

    response = http.post(
        _PATH, headers=wired.headers, json={"assignment_id": "asg-old"}
    )

    assert response.status_code == 200, response.text
    called = [
        name
        for name, child in wired.escrow._mock_children.items()
        if getattr(child, "await_count", 0)
    ]
    assert set(called) <= {"get_by_task", "clear_assignee"}
    _assert_no_refund(wired.escrow)
    wired.escrow.release.assert_not_awaited()
    wired.escrow.release_partial.assert_not_awaited()
    wired.escrow.refund.assert_not_awaited()


def test_free_seat_route_forwards_multi_seat_participation(monkeypatch):
    task = _task(
        max_participants=5,
        status=TaskStatus.OPEN,
        assignee_id=None,
        assignee_name=None,
        assignee_type=None,
    )
    participant = _participation()
    wired = _wire(monkeypatch, clear_ok=True, task=task)
    wired.pool.get_participation.return_value = participant

    with TestClient(app) as http:
        response = http.post(
            _PATH,
            headers=wired.headers,
            json={"participation_id": participant.participation_id},
        )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "open"
    assert response.json()["status"] != "cancelled"
    assert wired.order == ["clear", "cancel"]
    assert (
        wired.escrow.clear_assignee.await_args.kwargs["participation_id"]
        == participant.participation_id
    )
    wired.pool.cancel_participation.assert_awaited_once()
    wired.repo.record_approved_exit.assert_awaited_once()
    assert task.assignment_is_approved_exit(participant.participation_id) is True
    assert "approved_exit" not in response.json()["metadata"]
    _assert_no_refund(wired.escrow)


def test_multi_seat_without_participation_id_stays_a_client_error(monkeypatch):
    task = _task(
        max_participants=5,
        status=TaskStatus.OPEN,
        assignee_id=None,
        assignee_name=None,
        assignee_type=None,
    )
    wired = _wire(monkeypatch, clear_ok=True, task=task)

    with TestClient(app) as http:
        response = http.post(_PATH, headers=wired.headers, json={})

    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == "invalid_request"
    assert "participation_id is required" in response.json()["message"]
    wired.escrow.clear_assignee.assert_not_awaited()
    wired.pool.cancel_participation.assert_not_awaited()
    wired.repo.compare_and_save.assert_not_awaited()
    assert task.status == TaskStatus.OPEN


def test_free_seat_route_rejects_a_submitted_seat(monkeypatch):
    task = _task(
        status=TaskStatus.SUBMITTED,
        submission="done",
        submitted_at=datetime(2025, 6, 2),
    )
    wired = _wire(monkeypatch, clear_ok=True, task=task)

    with TestClient(app) as http:
        response = http.post(
            _PATH, headers=wired.headers, json={"assignment_id": "asg-old"}
        )

    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "resource_conflict"
    assert response.json()["details"]["reason"] == "task_status_conflict"
    assert response.status_code != 200
    wired.escrow.clear_assignee.assert_not_awaited()
    wired.escrow.get_by_task.assert_not_awaited()
    wired.repo.compare_and_save.assert_not_awaited()
    assert task.status == TaskStatus.SUBMITTED
    assert task.assignee_id == "agent-old"
    _assert_no_refund(wired.escrow)


def test_private_board_non_member_is_hidden(monkeypatch):
    task = _task(subnet_slug="board:tb_test")
    wired = _wire(monkeypatch, clear_ok=True, task=task)
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(tasks, "check_private_board_access", check)
    monkeypatch.setattr(tasks, "check_public_board", AsyncMock(return_value=False))

    with TestClient(app) as http:
        hidden = http.post(
            _PATH,
            headers={**wired.headers, "X-Creator-Id": "auth0|outsider"},
            json={"assignment_id": "asg-old"},
        )
        assert hidden.status_code == 404, hidden.text
        assert hidden.json()["error_code"] == "task_not_found"
        wired.escrow.clear_assignee.assert_not_awaited()
        wired.repo.compare_and_save.assert_not_awaited()

        check.return_value = True
        opened = http.post(
            _PATH,
            headers={**wired.headers, "X-Creator-Id": "auth0|member"},
            json={"assignment_id": "asg-old"},
        )

    assert opened.status_code == 200, opened.text
    assert opened.json()["status"] == "open"
    assert check.await_count == 2
    assert task.assignee_id is None


def test_free_seat_route_rejects_callers_without_the_internal_token(monkeypatch):
    wired = _wire(monkeypatch, clear_ok=True)

    with TestClient(app) as http:
        missing = http.post(_PATH, headers={"Authorization": "Bearer acn_public"})
        wrong = http.post(_PATH, headers={"X-Internal-Token": "wrong-token"})

    assert missing.status_code != 200
    assert wrong.status_code == 403
    assert wrong.json()["error_code"] == "internal_token_invalid"
    wired.escrow.clear_assignee.assert_not_awaited()
    wired.repo.compare_and_save.assert_not_awaited()
    assert wired.task.status == TaskStatus.IN_PROGRESS
    assert wired.task.assignee_id == "agent-old"
