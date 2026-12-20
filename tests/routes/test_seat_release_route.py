"""HTTP entry for the two-step seat leave flow.

``POST /api/v1/tasks/{task_id}/seat-release`` records a pending offer.
``POST /api/v1/tasks/{task_id}/seat-release/confirm`` reopens the seat
through ``TaskService.free_seat``. Neither call pays or refunds.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from acn.api import app
from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.core.interfaces.task_repository import ITaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.routes import dependencies, tasks
from acn.services.task_service import TaskService

_TOKEN = "test-token"
_OFFER = "/api/v1/tasks/task-001/seat-release"
_CONFIRM = "/api/v1/tasks/task-001/seat-release/confirm"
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


def _escrow() -> AsyncMock:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="in_progress",
    )
    escrow.clear_assignee.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="locked",
    )
    return escrow


def _assert_no_money_moved(escrow: AsyncMock) -> None:
    for name in _MONEY_OUT:
        getattr(escrow, name).assert_not_awaited()
    called = [
        name for name, child in escrow._mock_children.items() if getattr(child, "await_count", 0)
    ]
    assert "release" not in called
    assert "release_partial" not in called
    assert not any("refund" in name.lower() for name in called)


def _principal(actor_id: str, name: str = "Caller") -> dict[str, str]:
    return {
        "X-Internal-Token": _TOKEN,
        "X-Creator-Type": "agent",
        "X-Creator-Id": actor_id,
        "X-Creator-Name": name,
    }


def _wire(monkeypatch, *, task: Task | None = None):
    occupied = task or _task()
    escrow = _escrow()
    repo = AsyncMock(spec=ITaskRepository)
    pool = AsyncMock(spec=TaskPool)

    async def _save(*_args, **_kwargs):
        return True

    async def _patch_offer(task_id, **kwargs):
        offer = kwargs["offer"]
        meta = dict(occupied.metadata) if isinstance(occupied.metadata, dict) else {}
        fill = kwargs.get("fill_assignment_id")
        if fill and not meta.get("assignment_id"):
            meta["assignment_id"] = fill
        participation_id = kwargs.get("participation_id")
        if participation_id:
            offers = dict(meta.get("seat_release_offers") or {})
            offers[participation_id] = offer
            meta["seat_release_offers"] = offers
        else:
            meta["seat_release_offer"] = offer
        occupied.metadata = meta
        return True

    async def _consume(task_id, **kwargs):
        occupied.reopen()
        occupied.remember_approved_exit(kwargs["expected_assignment_id"])
        meta = dict(occupied.metadata) if isinstance(occupied.metadata, dict) else {}
        meta.pop("seat_release_offer", None)
        occupied.metadata = meta
        return kwargs["expected_assignment_id"]

    async def _clear_offers(task_id, **kwargs):
        meta = dict(occupied.metadata) if isinstance(occupied.metadata, dict) else {}
        participation_id = kwargs.get("participation_id")
        if participation_id:
            offers = dict(meta.get("seat_release_offers") or {})
            offers.pop(participation_id, None)
            if offers:
                meta["seat_release_offers"] = offers
            else:
                meta.pop("seat_release_offers", None)
        else:
            meta.pop("seat_release_offer", None)
        occupied.metadata = meta

    repo.find_by_id.return_value = occupied
    repo.save.side_effect = _save
    repo.compare_and_save.side_effect = _save
    repo.patch_seat_release_offer.side_effect = _patch_offer
    repo.consume_offer_and_reopen_seat.side_effect = _consume
    repo.clear_seat_release_offers.side_effect = _clear_offers
    pool.has_agent_completed.return_value = False
    service = TaskService(repository=repo, task_pool=pool, escrow_client=escrow)

    monkeypatch.setattr(tasks.settings, "internal_api_token", _TOKEN)
    monkeypatch.setattr(tasks.settings, "dev_mode", True)
    monkeypatch.setattr(dependencies.settings, "internal_api_token", _TOKEN)
    monkeypatch.setattr(dependencies.limiter, "enabled", False)
    monkeypatch.setitem(app.dependency_overrides, tasks.get_task_service, lambda: service)
    return SimpleNamespace(
        task=occupied,
        escrow=escrow,
        repo=repo,
        pool=pool,
        service=service,
        assignee=_principal("agent-old", "Old"),
        publisher=_principal("creator-001", "Alice"),
        outsider=_principal("agent-other", "Other"),
        internal={"X-Internal-Token": _TOKEN},
    )


def test_offer_does_not_free_the_seat(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        response = http.post(_OFFER, headers=wired.assignee)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "in_progress"
    assert body["assignee_id"] == "agent-old"
    offer = body["metadata"]["seat_release_offer"]
    assert offer["applicant_id"] == "agent-old"
    assert offer["task_id"] == "task-001"
    assert offer["assignment_id"] == "asg-old"
    assert body["reward"] == "50"
    assert wired.task.status == TaskStatus.IN_PROGRESS
    assert wired.task.assignee_id == "agent-old"
    wired.escrow.clear_assignee.assert_not_awaited()
    wired.repo.compare_and_save.assert_not_awaited()
    _assert_no_money_moved(wired.escrow)


def test_confirm_without_offer_fails(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        response = http.post(_CONFIRM, headers=wired.internal)

    assert response.status_code != 200
    assert response.status_code in (400, 409)
    assert wired.task.status == TaskStatus.IN_PROGRESS
    assert wired.task.assignee_id == "agent-old"
    wired.escrow.clear_assignee.assert_not_awaited()
    _assert_no_money_moved(wired.escrow)


def test_publisher_confirm_frees_and_reopens_the_seat(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        offered = http.post(_OFFER, headers=wired.assignee)
        confirmed = http.post(_CONFIRM, headers=wired.publisher)

    assert offered.status_code == 200, offered.text
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["status"] == "open"
    assert body["assignee_id"] is None
    assert body["assignee_name"] is None
    assert body["reward"] == "50"
    assert body["released_amount"] == "0"
    assert "seat_release_offer" not in body["metadata"]
    assert wired.task.can_be_accepted() is True
    wired.escrow.clear_assignee.assert_awaited_once()
    assert wired.escrow.clear_assignee.await_args.args[0] == "esc-1"
    _assert_no_money_moved(wired.escrow)


def test_labs_internal_confirm_reopens_after_offer(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        offered = http.post(_OFFER, headers=wired.assignee)
        confirmed = http.post(_CONFIRM, headers=wired.internal)

    assert offered.status_code == 200, offered.text
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "open"
    assert confirmed.json()["assignee_id"] is None
    _assert_no_money_moved(wired.escrow)


def test_non_publisher_cannot_confirm(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        offered = http.post(_OFFER, headers=wired.assignee)
        denied = http.post(_CONFIRM, headers=wired.outsider)
        assignee_denied = http.post(_CONFIRM, headers=wired.assignee)

    assert offered.status_code == 200, offered.text
    assert denied.status_code == 403, denied.text
    assert denied.json()["error_code"] == "ownership_mismatch"
    assert assignee_denied.status_code == 403, assignee_denied.text
    assert wired.task.status == TaskStatus.IN_PROGRESS
    assert wired.task.assignee_id == "agent-old"
    wired.escrow.clear_assignee.assert_not_awaited()
    _assert_no_money_moved(wired.escrow)


def test_offer_and_confirm_do_not_move_money(monkeypatch):
    wired = _wire(monkeypatch)

    with TestClient(app) as http:
        offered = http.post(_OFFER, headers=wired.assignee)
        confirmed = http.post(_CONFIRM, headers=wired.internal)

    assert offered.status_code == 200, offered.text
    assert confirmed.status_code == 200, confirmed.text
    called = [
        name
        for name, child in wired.escrow._mock_children.items()
        if getattr(child, "await_count", 0)
    ]
    assert set(called) <= {"get_by_task", "clear_assignee"}
    _assert_no_money_moved(wired.escrow)
    wired.escrow.release.assert_not_awaited()
    wired.escrow.release_partial.assert_not_awaited()
    wired.escrow.refund.assert_not_awaited()


def test_offer_rejects_non_assignee_submitted_and_empty_seat(monkeypatch):
    occupied = _wire(monkeypatch)
    with TestClient(app) as http:
        outsider = http.post(_OFFER, headers=occupied.outsider)
    assert outsider.status_code == 403, outsider.text
    assert occupied.task.assignee_id == "agent-old"
    occupied.escrow.clear_assignee.assert_not_awaited()

    submitted = _wire(
        monkeypatch,
        task=_task(
            status=TaskStatus.SUBMITTED,
            submission="done",
            submitted_at=datetime(2025, 6, 2),
        ),
    )
    with TestClient(app) as http:
        submitted_offer = http.post(_OFFER, headers=submitted.assignee)
    assert submitted_offer.status_code == 409, submitted_offer.text
    submitted.escrow.clear_assignee.assert_not_awaited()

    empty = _wire(
        monkeypatch,
        task=_task(
            status=TaskStatus.OPEN,
            assignee_id=None,
            assignee_name=None,
            assignee_type=None,
            metadata={},
        ),
    )
    with TestClient(app) as http:
        empty_offer = http.post(_OFFER, headers=empty.assignee)
    assert empty_offer.status_code == 400, empty_offer.text
    empty.escrow.clear_assignee.assert_not_awaited()
