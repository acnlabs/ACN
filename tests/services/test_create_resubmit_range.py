"""Create rejects an out-of-range resubmit cap before locking escrow."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.services.task_service import TaskService


def _service(escrow: AsyncMock, pool: AsyncMock) -> TaskService:
    return TaskService(
        repository=AsyncMock(),
        task_pool=pool,
        escrow_client=escrow,
    )


@pytest.mark.asyncio
async def test_out_of_range_resubmit_cap_does_not_lock_escrow():
    escrow = AsyncMock()
    pool = AsyncMock()
    service = _service(escrow, pool)
    with pytest.raises(ValueError, match="database range"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="cap",
            description="cap",
            reward="10",
            use_escrow=True,
            max_resubmit_attempts=2147483648,
        )
    escrow.lock_v2.assert_not_awaited()
    pool.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_accepts_max_resubmit_attempts_and_compensates_failed_write():
    escrow = AsyncMock()
    escrow.lock_v2.return_value = EscrowDetailResult(success=True, escrow_id="esc-1")
    escrow.refund_v2.return_value = EscrowDetailResult(success=True, escrow_id="esc-1")
    pool = AsyncMock()
    pool.add.side_effect = RuntimeError("int out of range")
    service = _service(escrow, pool)
    service.repository.find_by_id.return_value = None
    with pytest.raises(RuntimeError, match="int out of range"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="cap",
            description="cap",
            reward="10",
            use_escrow=True,
            max_resubmit_attempts=3,
        )
    escrow.lock_v2.assert_awaited_once()
    escrow.refund_v2.assert_awaited_once()
    assert escrow.refund_v2.await_args.args[0] == "esc-1"
