"""Seat payment idempotency keys distinguish seats, actions, and retries."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from acn.core.interfaces.escrow_provider import EscrowDetailResult, ReleaseResult
from acn.core.interfaces.settlement_outbox_repository import SettlementEvent
from acn.services.escrow_client import AgentPlanetEscrowProvider
from acn.services.seat_dedup import (
    already_paid_with_known_key,
    legacy_seat_keys,
    seat_dedup_key,
)
from acn.services.settlement_worker import SettlementWorker


def test_approved_key_shape_omits_amount_payer_and_payee() -> None:
    key = seat_dedup_key("task-1", "part-a", "pay")
    assert key == "seat:task-1:part-a:pay"
    assert "10" not in key
    assert "agent-1" not in key
    assert "creator-1" not in key


def test_same_person_two_seats_do_not_collide() -> None:
    first = seat_dedup_key("task-1", "part-a", "release_partial")
    second = seat_dedup_key("task-1", "part-b", "release_partial")
    assert first != second
    assert first == "seat:task-1:part-a:release_partial"
    assert second == "seat:task-1:part-b:release_partial"


def test_pay_refund_and_release_use_different_keys() -> None:
    pay = seat_dedup_key("task-1", "part-a", "pay")
    refund = seat_dedup_key("task-1", "part-a", "refund")
    release = seat_dedup_key("task-1", "part-a", "release")
    partial = seat_dedup_key("task-1", "part-a", "release_partial")
    assert len({pay, refund, release, partial}) == 4


def test_legacy_old_pay_key_is_recognized_for_retry() -> None:
    keys = legacy_seat_keys("task-1", "part-a", "release_partial")
    assert "task-1:part-a:pay" in keys
    assert seat_dedup_key("task-1", "part-a", "release_partial") in keys
    assert already_paid_with_known_key(
        ["task-1:part-a:pay"],
        "task-1",
        "part-a",
        "release_partial",
    )
    assert already_paid_with_known_key(
        ["seat:task-1:part-a:release_partial"],
        "task-1",
        "part-a",
        "release_partial",
    )


@pytest.mark.asyncio
async def test_worker_sends_new_seat_key_and_retry_is_same() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, proof="rcpt-1"
    )
    worker = SettlementWorker(outbox=MagicMock(), escrow_provider=escrow)
    event = SettlementEvent(
        event_id="evt-1",
        task_id="task-1",
        trigger="pay",
        payload={
            "task_id": "task-1",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "participation_id": "part-a",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )
    await worker._step_escrow_release(event)
    await worker._step_escrow_release(event)
    keys = [call.kwargs["idempotency_key"] for call in escrow.release_partial.await_args_list]
    expected = "seat:task-1:part-a:release_partial"
    assert keys == [expected, expected]


def _multi_event(participation_id: str, assignee_id: str = "agent-1") -> SettlementEvent:
    return SettlementEvent(
        event_id=f"evt-{participation_id}",
        task_id="task-1",
        trigger="pay",
        payload={
            "task_id": "task-1",
            "creator_id": "creator-1",
            "assignee_id": assignee_id,
            "participation_id": participation_id,
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": True,
        },
        step_status={"escrow_release": "pending"},
    )


@pytest.mark.asyncio
async def test_worker_two_seats_same_person_send_distinct_keys() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, proof="rcpt-1"
    )
    worker = SettlementWorker(outbox=MagicMock(), escrow_provider=escrow)
    await worker._step_escrow_release(_multi_event("part-a"))
    await worker._step_escrow_release(_multi_event("part-b"))
    keys = [call.kwargs["idempotency_key"] for call in escrow.release_partial.await_args_list]
    assert keys == [
        "seat:task-1:part-a:release_partial",
        "seat:task-1:part-b:release_partial",
    ]


@pytest.mark.asyncio
async def test_worker_legacy_stored_key_skips_retry_payout() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(
        success=True, proof="rcpt-1"
    )
    stored = MagicMock()
    stored.metadata = {"seat_paid_keys": ["task-1:part-a:pay"]}
    tasks = AsyncMock()
    tasks.find_by_id.return_value = stored
    worker = SettlementWorker(
        outbox=MagicMock(), escrow_provider=escrow, task_repository=tasks
    )
    await worker._step_escrow_release(_multi_event("part-a"))
    escrow.release_partial.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_full_release_uses_release_action() -> None:
    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.submit_v2.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="submitted"
    )
    escrow.release.return_value = ReleaseResult(success=True, proof="rcpt-full")
    worker = SettlementWorker(outbox=MagicMock(), escrow_provider=escrow)
    event = SettlementEvent(
        event_id="evt-full",
        task_id="task-1",
        trigger="pay",
        payload={
            "task_id": "task-1",
            "creator_id": "creator-1",
            "assignee_id": "agent-1",
            "reward": "10",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": False,
        },
        step_status={"escrow_release": "pending"},
    )
    await worker._step_escrow_release(event)
    assert escrow.release.await_args.kwargs["idempotency_key"] == "seat:task-1:task:release"


@pytest.mark.asyncio
async def test_task_service_release_and_refund_keys_differ() -> None:
    from acn.core.entities.task import Task, TaskStatus
    from acn.core.interfaces.escrow_provider import EscrowResult
    from acn.services.task_service import TaskService

    escrow = AsyncMock()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="in_progress"
    )
    escrow.release_partial.return_value = ReleaseResult(success=True, proof="rcpt")
    escrow.refund.return_value = EscrowResult(success=True)
    repo = AsyncMock()
    task = Task(
        task_id="task-1",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Owner",
        title="Seats",
        description="Seats",
        reward="10",
        reward_currency="credits",
        max_participants=2,
        status=TaskStatus.OPEN,
        use_escrow=True,
        total_budget="20",
        released_amount="0",
    )
    repo.find_by_id.return_value = task
    repo.save.return_value = task
    repo.compare_and_save.return_value = True
    service = TaskService(
        repository=repo, task_pool=AsyncMock(), escrow_client=escrow
    )
    await service._distribute_reward(
        task=task,
        amount=10,
        description="seat a",
        participant_id="agent-1",
        participation_id="part-a",
    )
    await service._distribute_reward(
        task=task,
        amount=10,
        description="seat b",
        participant_id="agent-1",
        participation_id="part-b",
    )
    release_keys = [
        call.kwargs["idempotency_key"] for call in escrow.release_partial.await_args_list
    ]
    assert release_keys == [
        "seat:task-1:part-a:release_partial",
        "seat:task-1:part-b:release_partial",
    ]
    task.status = TaskStatus.OPEN
    task.released_amount = "0"
    repo.find_by_id.return_value = task
    await service.cancel_task("task-1", "creator-1")
    refund_key = escrow.refund.await_args.kwargs["idempotency_key"]
    assert refund_key == "seat:task-1:task:refund"
    assert refund_key not in release_keys


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "idempotency_key",
    ["task-1:part-a:pay", "seat:task-1:part-a:release_partial"],
)
async def test_keyed_409_retry_is_success_for_old_and_new_keys(
    monkeypatch: pytest.MonkeyPatch,
    idempotency_key: str,
) -> None:
    import acn.services.escrow_client as client_mod

    class _Response:
        status_code = 409
        content = b"{}"
        text = "{}"

        def json(self) -> dict:
            return {}

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, headers=None, json=None):
            del url, json
            assert headers is not None
            assert headers["Idempotency-Key"] == idempotency_key
            return _Response()

    monkeypatch.setattr(client_mod.httpx, "AsyncClient", _Client)
    provider = AgentPlanetEscrowProvider(
        "http://backend.test",
        timeout=0.01,
        internal_token="internal-test-token",
    )
    result = await provider.release_partial(
        escrow_id="esc-1",
        recipient_id="agent-1",
        amount=10,
        idempotency_key=idempotency_key,
    )
    assert result.success is True
    assert result.proof == idempotency_key
