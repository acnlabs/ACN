"""Stale settlement handlers must not write back after timeout takeover."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from acn.core.interfaces.escrow_provider import (
    EscrowDetailResult,
    IEscrowProvider,
    ReleaseResult,
)
from acn.core.interfaces.settlement_outbox_repository import SettlementEvent
from acn.services.reputation_service import ReputationService
from acn.services.settlement_worker import SettlementWorker

from ._settlement_fakes import (
    FakeReputationRepository,
    FakeSettlementOutboxRepository,
)


def _event(event_id: str = "evt-1") -> SettlementEvent:
    return SettlementEvent(
        event_id=event_id,
        task_id="task-1",
        trigger="review_pass",
        payload={
            "task_id": "task-1",
            "creator_id": "user-creator",
            "assignee_id": "agent-worker",
            "reward": "100",
            "reward_currency": "credits",
            "use_escrow": True,
            "is_multi": False,
            "metadata": {},
        },
    )


def _happy_escrow() -> AsyncMock:
    escrow = AsyncMock(spec=IEscrowProvider)
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True, escrow_id="esc-1", status="submitted"
    )
    escrow.release.return_value = ReleaseResult(
        success=True, agent_amount=85.0, acn_amount=3.0, provider_amount=12.0
    )
    return escrow


def _worker(outbox: FakeSettlementOutboxRepository, escrow: AsyncMock) -> SettlementWorker:
    return SettlementWorker(
        outbox=outbox,
        escrow_provider=escrow,
        reputation_service=ReputationService(FakeReputationRepository()),
    )


@pytest.mark.asyncio
async def test_stale_mark_done_after_sweep_and_reclaim_affects_zero_rows() -> None:
    outbox = FakeSettlementOutboxRepository()
    event = _event()
    assert await outbox.enqueue(event) is True

    first = await outbox.claim_batch(limit=1, now=datetime.now(UTC))
    assert len(first) == 1
    stale_version = first[0].claim_version

    swept = await outbox.sweep_stuck_paying(older_than=datetime.now(UTC) + timedelta(seconds=1))
    assert swept == 1

    second = await outbox.claim_batch(limit=1, now=datetime.now(UTC))
    assert len(second) == 1
    assert second[0].claim_version != stale_version

    assert await outbox.mark_done(event.event_id, claim_version=stale_version) is False
    row = outbox.get_row(event.event_id)
    assert row["state"] == "paying"
    assert row["claim_version"] == second[0].claim_version

    assert (
        await outbox.update_step_status(
            event.event_id,
            claim_version=stale_version,
            step="escrow_release",
            status="done",
        )
        is False
    )
    assert row["step_status"]["escrow_release"] == "pending"

    assert await outbox.mark_done(event.event_id, claim_version=second[0].claim_version) is True
    assert outbox.get_row(event.event_id)["state"] == "done"


@pytest.mark.asyncio
async def test_stale_worker_cannot_overwrite_new_handler_result() -> None:
    outbox = FakeSettlementOutboxRepository()
    event = _event()
    assert await outbox.enqueue(event) is True

    stale_batch = await outbox.claim_batch(limit=1, now=datetime.now(UTC))
    stale_event = stale_batch[0]

    await outbox.sweep_stuck_paying(older_than=datetime.now(UTC) + timedelta(seconds=1))
    fresh_batch = await outbox.claim_batch(limit=1, now=datetime.now(UTC))
    escrow = _happy_escrow()
    worker = _worker(outbox, escrow)

    await worker._process_event(fresh_batch[0])
    assert outbox.get_row(event.event_id)["state"] == "done"

    await worker._process_event(stale_event)
    row = outbox.get_row(event.event_id)
    assert row["state"] == "done"
    assert row["claim_version"] == fresh_batch[0].claim_version


@pytest.mark.asyncio
async def test_later_batch_item_skipped_after_timeout_sweep() -> None:
    outbox = FakeSettlementOutboxRepository()
    first = _event("evt-1")
    second = _event("evt-2")
    assert await outbox.enqueue(first) is True
    assert await outbox.enqueue(second) is True

    claimed = await outbox.claim_batch(limit=2, now=datetime.now(UTC))
    assert len(claimed) == 2
    later = next(item for item in claimed if item.event_id == "evt-2")

    await outbox.sweep_stuck_paying(older_than=datetime.now(UTC) + timedelta(seconds=1))
    escrow = _happy_escrow()
    worker = _worker(outbox, escrow)
    await worker._process_event(later)

    row = outbox.get_row("evt-2")
    assert row["state"] == "retrying"
    escrow.release.assert_not_awaited()
