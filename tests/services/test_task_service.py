"""Unit Tests for TaskService — Multi-Participant Flows

Tests business logic for join, submit, review, and cancel participation
using mocked dependencies (no Redis, no network).
"""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from acn.core.entities.task import (
    Participation,
    ParticipationStatus,
    Task,
    TaskStatus,
)
from acn.core.interfaces.escrow_provider import EscrowDetailResult
from acn.core.interfaces.task_repository import ITaskRepository
from acn.infrastructure.task_pool import TaskPool
from acn.services.escrow_client import AgentPlanetEscrowProvider
from acn.services.task_service import EscrowClearFailed, TaskService, TaskStatusConflict

# ============================================================================
# Helpers
# ============================================================================


def _make_task(**overrides) -> Task:
    defaults = {
        "task_id": "task-001",
        "creator_type": "human",
        "creator_id": "creator-001",
        "creator_name": "Alice",
        "title": "Test Multi Task",
        "description": "A multi-participant task",
        "reward": "50",
        "reward_currency": "credits",
        "max_participants": 5,
    }
    defaults.update(overrides)
    return Task(**defaults)


def _make_participation(**overrides) -> Participation:
    defaults = {
        "participation_id": "part-001",
        "task_id": "task-001",
        "participant_id": "agent-001",
        "participant_name": "Bot-1",
        "participant_type": "agent",
        "status": ParticipationStatus.ACTIVE,
        "joined_at": datetime(2025, 6, 1),
    }
    defaults.update(overrides)
    return Participation(**defaults)


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def mock_repo():
    """Mock ITaskRepository"""
    repo = AsyncMock(spec=ITaskRepository)
    return repo


@pytest.fixture
def mock_task_pool(mock_repo):
    """Mock TaskPool wrapping a mock repository"""
    pool = AsyncMock(spec=TaskPool)
    pool.repository = mock_repo
    return pool


@pytest.fixture
def service(mock_repo, mock_task_pool):
    """TaskService with mocked dependencies"""
    svc = TaskService(
        repository=mock_repo,
        task_pool=mock_task_pool,
        payment_manager=None,
        webhook_service=None,
        activity_service=None,
        escrow_client=None,
        agent_repository=None,
    )
    return svc


# ============================================================================
# accept_task — Multi-Participant Join
# ============================================================================


class TestAcceptTaskMultiParticipant:
    """Test accept_task branching into multi-participant join flow"""

    async def test_join_creates_participation(self, service, mock_repo, mock_task_pool):
        """accept_task on multi-participant task creates participation"""
        task = _make_task()  # max_participants=5 → _is_multi() = True
        mock_repo.find_by_id.return_value = task
        mock_task_pool.join_task.return_value = "part-new-001"
        updated_task = _make_task(active_participants_count=1)
        mock_repo.find_by_id.side_effect = [task, updated_task]

        result_task, pid = await service.accept_task(
            task_id="task-001",
            agent_id="agent-001",
            agent_name="Bot-1",
            agent_type="agent",
        )

        assert pid == "part-new-001"
        mock_task_pool.join_task.assert_awaited_once()
        call_kwargs = mock_task_pool.join_task.call_args
        assert call_kwargs.kwargs["task_id"] == "task-001"
        assert call_kwargs.kwargs["max_completions"] == 5  # passed as max_participants

    async def test_accept_single_participant_returns_none_pid(
        self, service, mock_repo, mock_task_pool
    ):
        """accept_task on single-participant task returns pid=None"""
        task = _make_task(max_participants=1)  # single-participant
        mock_repo.find_by_id.return_value = task
        mock_repo.save.return_value = None
        mock_task_pool.has_agent_completed.return_value = False

        result_task, pid = await service.accept_task(
            task_id="task-001",
            agent_id="agent-001",
            agent_name="Bot-1",
        )

        assert pid is None
        mock_task_pool.join_task.assert_not_awaited()


# ============================================================================
# submit_task — Multi-Participant Submit
# ============================================================================


class TestSubmitTaskMultiParticipant:
    """Test submit_task for multi-participant tasks"""

    async def test_submit_with_explicit_participation_id(self, service, mock_repo, mock_task_pool):
        """submit_task with participation_id resolves and submits"""
        task = _make_task(auto_approve=False)
        p = _make_participation()
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p

        await service.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Here is my work",
            participation_id="part-001",
        )

        assert p.status == ParticipationStatus.SUBMITTED
        assert p.submission == "Here is my work"
        mock_repo.save_participation.assert_awaited_once_with(p, expected_status="active")

    async def test_submit_auto_find_participation(self, service, mock_repo, mock_task_pool):
        """submit_task without participation_id auto-finds active participation"""
        task = _make_task(auto_approve=False)
        p = _make_participation()
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_user_participation.return_value = p

        await service.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Auto-found work",
        )

        assert p.status == ParticipationStatus.SUBMITTED
        mock_task_pool.get_user_participation.assert_awaited_once()

    async def test_submit_wrong_owner_raises(self, service, mock_repo, mock_task_pool):
        """submit_task with wrong agent for participation raises PermissionError"""
        task = _make_task()
        p = _make_participation(participant_id="agent-999")
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p

        with pytest.raises(PermissionError, match="belongs to another"):
            await service.submit_task(
                task_id="task-001",
                agent_id="agent-001",
                submission="work",
                participation_id="part-001",
            )

    async def test_submit_auto_approval(self, service, mock_repo, mock_task_pool):
        """submit_task with auto_approve=True triggers _auto_complete_participation"""
        task = _make_task(auto_approve=True)
        p = _make_participation()
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p
        mock_task_pool.complete_participation.return_value = 1
        mock_task_pool.record_completion.return_value = None

        await service.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Auto work",
            participation_id="part-001",
        )

        mock_task_pool.complete_participation.assert_awaited_once()


# ============================================================================
# review_participation
# ============================================================================


class TestReviewParticipation:
    """Test review_participation (approve / reject)"""

    async def test_approve_participation(self, service, mock_repo, mock_task_pool):
        """Approving a participation completes it and records completion"""
        task = _make_task()
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p
        mock_task_pool.complete_participation.return_value = 1
        mock_task_pool.record_completion.return_value = None

        await service.review_participation(
            task_id="task-001",
            approver_id="creator-001",
            approved=True,
            participation_id="part-001",
            notes="Good work",
        )

        mock_task_pool.complete_participation.assert_awaited_once()
        mock_task_pool.record_completion.assert_awaited_once()

    async def test_reject_participation(self, service, mock_repo, mock_task_pool):
        """Rejecting a participation sets status to rejected"""
        task = _make_task()
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p

        await service.review_participation(
            task_id="task-001",
            approver_id="creator-001",
            approved=False,
            participation_id="part-001",
            notes="Incomplete",
        )

        assert p.status == ParticipationStatus.REJECTED
        assert p.rejection_reason == "Incomplete"
        mock_repo.save_participation.assert_awaited_once()

    async def test_review_not_creator_raises(self, service, mock_repo, mock_task_pool):
        """Non-creator cannot review"""
        task = _make_task()
        mock_repo.find_by_id.return_value = task

        with pytest.raises(PermissionError, match="Only the task creator"):
            await service.review_participation(
                task_id="task-001",
                approver_id="hacker-001",
                approved=True,
                participation_id="part-001",
            )

    async def test_approve_exhausts_task(self, service, mock_repo, mock_task_pool):
        """When max_participants reached, task is COMPLETED and remaining are cancelled"""
        task = _make_task(max_participants=3)
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_participation.return_value = p
        mock_task_pool.complete_participation.return_value = 3  # reached max
        mock_task_pool.record_completion.return_value = None
        mock_task_pool.batch_cancel_participations.return_value = 2

        await service.review_participation(
            task_id="task-001",
            approver_id="creator-001",
            approved=True,
            participation_id="part-001",
        )

        mock_task_pool.batch_cancel_participations.assert_awaited_once_with(
            "task-001", session=None
        )
        # Task should be saved as COMPLETED
        mock_repo.save.assert_awaited()
        saved_task = mock_repo.save.call_args[0][0]
        assert saved_task.status == TaskStatus.COMPLETED

    async def test_review_delegates_to_single_participant(self, service, mock_repo, mock_task_pool):
        """For single-participant task, review_participation delegates to complete_task"""
        task = _make_task(max_participants=1)  # single-participant
        task.status = TaskStatus.SUBMITTED
        mock_repo.find_by_id.return_value = task
        mock_repo.save.return_value = None
        mock_task_pool.record_completion.return_value = None

        await service.review_participation(
            task_id="task-001",
            approver_id="creator-001",
            approved=True,
        )

        # Should NOT use participation methods
        mock_task_pool.get_participation.assert_not_awaited()
        mock_task_pool.complete_participation.assert_not_awaited()


# ============================================================================
# cancel_participation
# ============================================================================


class TestCancelParticipation:
    """Test cancel_participation"""

    async def test_cancel_by_participant(self, service, mock_repo, mock_task_pool):
        """Participant can cancel their own participation"""
        p = _make_participation()
        mock_task_pool.get_participation.return_value = p
        mock_task_pool.cancel_participation.return_value = None
        mock_repo.find_by_id.return_value = _make_task()

        await service.cancel_participation(
            task_id="task-001",
            participation_id="part-001",
            canceller_id="agent-001",
        )

        mock_task_pool.cancel_participation.assert_awaited_once_with(
            "part-001", "task-001", expected_status="active"
        )

    async def test_cancel_by_other_user_raises(self, service, mock_repo, mock_task_pool):
        """Non-participant cannot cancel someone else's participation"""
        p = _make_participation(participant_id="agent-001")
        mock_task_pool.get_participation.return_value = p

        with pytest.raises(PermissionError, match="Only the participant"):
            await service.cancel_participation(
                task_id="task-001",
                participation_id="part-001",
                canceller_id="agent-999",
            )

    async def test_cancel_nonexistent_raises(self, service, mock_repo, mock_task_pool):
        """Cannot cancel a nonexistent participation"""
        mock_task_pool.get_participation.return_value = None

        with pytest.raises(ValueError, match="not found"):
            await service.cancel_participation(
                task_id="task-001",
                participation_id="part-nonexistent",
                canceller_id="agent-001",
            )

    async def test_cancel_wrong_task_raises(self, service, mock_repo, mock_task_pool):
        """Cannot cancel participation from a different task"""
        p = _make_participation(task_id="other-task")
        mock_task_pool.get_participation.return_value = p

        with pytest.raises(ValueError, match="does not belong"):
            await service.cancel_participation(
                task_id="task-001",
                participation_id="part-001",
                canceller_id="agent-001",
            )


# ============================================================================
# _resolve_participation
# ============================================================================


class TestResolveParticipation:
    """Test _resolve_participation helper"""

    async def test_resolve_by_explicit_id(self, service, mock_task_pool):
        """Resolves by explicit participation_id"""
        p = _make_participation()
        mock_task_pool.get_participation.return_value = p

        result = await service._resolve_participation("task-001", "agent-001", "part-001")
        assert result.participation_id == "part-001"

    async def test_resolve_auto_find(self, service, mock_task_pool):
        """Auto-finds user's active participation when no ID given"""
        p = _make_participation()
        mock_task_pool.get_user_participation.return_value = p

        result = await service._resolve_participation("task-001", "agent-001", None)
        assert result.participation_id == "part-001"
        mock_task_pool.get_user_participation.assert_awaited_once()

    async def test_resolve_no_active_raises(self, service, mock_task_pool):
        """Raises when no active participation found"""
        mock_task_pool.get_user_participation.return_value = None

        with pytest.raises(ValueError, match="No active participation"):
            await service._resolve_participation("task-001", "agent-001", None)

    async def test_resolve_wrong_owner_raises(self, service, mock_task_pool):
        """Raises when participation belongs to another user"""
        p = _make_participation(participant_id="agent-999")
        mock_task_pool.get_participation.return_value = p

        with pytest.raises(PermissionError, match="belongs to another"):
            await service._resolve_participation("task-001", "agent-001", "part-001")


class TestSubmitAttestation:
    async def test_submit_hangs_workspace_owner_slip(
        self, mock_repo, mock_task_pool
    ):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-001",
                task_id="task-001",
            )
        )
        ws.repository.find_workspace = AsyncMock(
            return_value=SimpleNamespace(admit="org", task_id=None)
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            payment_manager=None,
            webhook_service=None,
            activity_service=None,
            escrow_client=None,
            workspace_service=ws,
        )
        task = _make_task(
            max_participants=1,
            assignee_id="agent-001",
            status=TaskStatus.IN_PROGRESS,
        )
        mock_repo.find_by_id.return_value = task
        mock_repo.compare_and_save.return_value = True

        result = await svc.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Here is my work",
            attestation_id="att_1",
        )
        assert result.metadata["attestation_id"] == "att_1"
        assert result.submission_artifacts[-1]["kind"] == "workspace_attestation"
        assert result.submission_artifacts[-1]["attestation_id"] == "att_1"

    async def test_submit_rejects_wrong_worker(self, mock_repo, mock_task_pool):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-other",
                task_id="task-001",
            )
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            workspace_service=ws,
        )
        task = _make_task(
            max_participants=1,
            assignee_id="agent-001",
            status=TaskStatus.IN_PROGRESS,
        )
        mock_repo.find_by_id.return_value = task
        with pytest.raises(PermissionError, match="attestation.agent_id"):
            await svc.submit_task(
                task_id="task-001",
                agent_id="agent-001",
                submission="Here is my work",
                attestation_id="att_1",
            )

    async def test_submit_rejects_unscoped_org_slip(
        self, mock_repo, mock_task_pool
    ):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-001",
                task_id=None,
            )
        )
        ws.repository.find_workspace = AsyncMock(
            return_value=SimpleNamespace(admit="org", task_id=None)
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            workspace_service=ws,
        )
        task = _make_task(
            max_participants=1,
            assignee_id="agent-001",
            status=TaskStatus.IN_PROGRESS,
        )
        mock_repo.find_by_id.return_value = task
        with pytest.raises(ValueError, match="task_id"):
            await svc.submit_task(
                task_id="task-001",
                agent_id="agent-001",
                submission="Here is my work",
                attestation_id="att_1",
            )

    async def test_submit_task_workspace_without_slip_task_id(
        self, mock_repo, mock_task_pool
    ):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-001",
                task_id=None,
            )
        )
        ws.repository.find_workspace = AsyncMock(
            return_value=SimpleNamespace(admit="task", task_id="task-001")
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            payment_manager=None,
            webhook_service=None,
            activity_service=None,
            escrow_client=None,
            workspace_service=ws,
        )
        task = _make_task(
            max_participants=1,
            assignee_id="agent-001",
            status=TaskStatus.IN_PROGRESS,
        )
        mock_repo.find_by_id.return_value = task
        mock_repo.compare_and_save.return_value = True
        result = await svc.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Here is my work",
            attestation_id="att_1",
        )
        assert result.metadata["attestation_id"] == "att_1"

    async def test_multi_submit_hangs_slip_on_task_metadata(
        self, mock_repo, mock_task_pool
    ):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-001",
                task_id="task-001",
            )
        )
        ws.repository.find_workspace = AsyncMock(
            return_value=SimpleNamespace(admit="org", task_id=None)
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            payment_manager=None,
            webhook_service=None,
            activity_service=None,
            escrow_client=None,
            workspace_service=ws,
        )
        task = _make_task(auto_approve=False)
        p = _make_participation()
        mock_repo.find_by_id.return_value = task
        mock_task_pool.get_user_participation.return_value = p

        result = await svc.submit_task(
            task_id="task-001",
            agent_id="agent-001",
            submission="Here is my work",
            attestation_id="att_1",
        )
        assert result.metadata["attestation_id"] == "att_1"
        assert result.metadata["workspace_id"] == "ws_1"
        slips = result.metadata["attestations"]
        assert len(slips) == 1
        assert slips[0]["agent_id"] == "agent-001"
        assert slips[0]["participation_id"] == "part-001"
        assert slips[0]["attestation_id"] == "att_1"
        mock_repo.save.assert_awaited()
        mock_repo.save_participation.assert_awaited_once_with(p, expected_status="active")
        assert p.submission_artifacts[-1]["attestation_id"] == "att_1"

    async def test_submit_rejects_other_task_workspace(
        self, mock_repo, mock_task_pool
    ):
        from types import SimpleNamespace

        ws = AsyncMock()
        ws.repository.find_attestation = AsyncMock(
            return_value=SimpleNamespace(
                attestation_id="att_1",
                workspace_id="ws_1",
                agent_id="agent-001",
                task_id=None,
            )
        )
        ws.repository.find_workspace = AsyncMock(
            return_value=SimpleNamespace(admit="task", task_id="task-other")
        )
        svc = TaskService(
            repository=mock_repo,
            task_pool=mock_task_pool,
            workspace_service=ws,
        )
        task = _make_task(
            max_participants=1,
            assignee_id="agent-001",
            status=TaskStatus.IN_PROGRESS,
        )
        mock_repo.find_by_id.return_value = task
        with pytest.raises(ValueError, match="different task"):
            await svc.submit_task(
                task_id="task-001",
                agent_id="agent-001",
                submission="Here is my work",
                attestation_id="att_1",
            )


@pytest.mark.parametrize("status,submitted_at", [
    (ParticipationStatus.SUBMITTED, datetime(2025, 6, 2)),
    (ParticipationStatus.SUBMITTED, None),
    (ParticipationStatus.REJECTED, datetime(2025, 6, 2)),
    (ParticipationStatus.COMPLETED, datetime(2025, 6, 2)),
    (ParticipationStatus.CANCELLED, None),
    (ParticipationStatus.ACTIVE, datetime(2025, 6, 2)),
])
async def test_withdraw_cannot_reopen_delivered_share(service, mock_task_pool, status, submitted_at):
    from acn.services.task_service import TaskStatusConflict

    mock_task_pool.get_participation.return_value = _make_participation(
        status=status, submitted_at=submitted_at,
    )
    with pytest.raises(TaskStatusConflict):
        await service.cancel_participation("task-001", "part-001", "agent-001")
    mock_task_pool.cancel_participation.assert_not_awaited()


async def test_withdraw_conflicts_with_concurrent_submission(service, mock_task_pool):
    from acn.services.task_service import TaskStatusConflict

    mock_task_pool.get_participation.return_value = _make_participation()
    mock_task_pool.cancel_participation.side_effect = ValueError(
        "Participation is no longer in the expected status"
    )
    with pytest.raises(TaskStatusConflict):
        await service.cancel_participation("task-001", "part-001", "agent-001")
    mock_task_pool.cancel_participation.assert_awaited_once_with(
        "part-001", "task-001", expected_status="active",
    )


async def test_withdraw_pending_application(service, mock_repo, mock_task_pool):
    mock_task_pool.get_participation.return_value = _make_participation(
        status=ParticipationStatus.APPLIED,
    )
    mock_repo.find_by_id.return_value = _make_task()
    await service.cancel_participation("task-001", "part-001", "agent-001")
    mock_task_pool.cancel_participation.assert_awaited_once_with(
        "part-001", "task-001", expected_status="applied",
    )


async def test_submit_cannot_revive_concurrently_withdrawn_seat(service, mock_repo, mock_task_pool):
    from acn.services.task_service import TaskStatusConflict

    mock_repo.find_by_id.return_value = _make_task(auto_approve=True)
    mock_task_pool.get_participation.return_value = _make_participation()
    mock_repo.save_participation.side_effect = ValueError(
        "Participation is no longer in the expected status"
    )
    with pytest.raises(TaskStatusConflict):
        await service.submit_task("task-001", "agent-001", "late work", participation_id="part-001")
    mock_task_pool.complete_participation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("subnet_slug", [None, "private-subnet"])
async def test_task_creation_records_activity_for_public_and_ordinary_subnets(
    service, mock_task_pool, subnet_slug
):
    service.activity = AsyncMock()
    task = await service.create_task(
        creator_type="human",
        creator_id="creator-001",
        creator_name="Alice",
        title="Task title",
        description="Task description",
        subnet_slug=subnet_slug,
    )

    mock_task_pool.add.assert_awaited_once_with(task)
    service.activity.record_task_created.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_board_scope_is_set_before_task_is_saved(service, mock_task_pool):
    service.activity = AsyncMock()
    task = await service.create_task(
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Private task",
        description="Private task",
        private_board_id="tb_test",
    )
    assert task.subnet_slug == "board:tb_test"
    mock_task_pool.add.assert_awaited_once_with(task)
    service.activity.record_task_created.assert_not_awaited()

    with pytest.raises(ValueError, match="Reserved task scope"):
        await service.create_task(
            creator_type="human",
            creator_id="owner",
            creator_name="Owner",
            title="Forged task",
            description="Forged task",
            subnet_slug="board:tb_test",
        )
    assert mock_task_pool.add.await_count == 1


@pytest.mark.asyncio
async def test_private_board_accept_requires_verified_matching_scope(service, mock_repo, mock_task_pool):
    task = _make_task(max_participants=1, subnet_slug="board:tb_private")
    mock_repo.find_by_id.return_value = task
    mock_task_pool.has_agent_completed.return_value = False

    for scope in (None, "board:tb_other"):
        with pytest.raises(PermissionError, match="Private board access required"):
            await service.accept_task(task.task_id, "agent-001", "Bot", authorized_board_scope=scope)

    accepted, _ = await service.accept_task(
        task.task_id, "agent-001", "Bot", authorized_board_scope=task.subnet_slug
    )
    assert accepted.assignee_id == "agent-001"


# ============================================================================
# free_seat — release the ACN seat only after escrow clear succeeds
# ============================================================================


def _escrow_row(*, clear_ok: bool = True) -> AsyncMock:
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


def _occupied_single(**overrides) -> Task:
    fields = {
        "max_participants": 1,
        "status": TaskStatus.IN_PROGRESS,
        "assignee_id": "agent-old",
        "assignee_name": "Old",
        "assignee_type": "agent",
        "metadata": {"assignment_id": "asg-old"},
    }
    fields.update(overrides)
    return _make_task(**fields)


def _assert_no_money_movement(escrow: AsyncMock) -> None:
    escrow.release.assert_not_awaited()
    escrow.release_partial.assert_not_awaited()
    escrow.refund.assert_not_awaited()
    escrow.refund_v2.assert_not_awaited()
    escrow.lock.assert_not_awaited()
    escrow.lock_v2.assert_not_awaited()


async def test_free_seat_lets_a_different_executor_accept(service, mock_repo, mock_task_pool):
    task = _occupied_single()
    escrow = _escrow_row()
    service.escrow = escrow
    order: list[str] = []

    async def _clear(*_args, **_kwargs):
        order.append("clear")
        return EscrowDetailResult(success=True, escrow_id="esc-1", status="locked")

    async def _save(*_args, **_kwargs):
        order.append("save")
        return True

    escrow.clear_assignee.side_effect = _clear
    mock_repo.find_by_id.return_value = task
    mock_repo.compare_and_save.side_effect = _save
    mock_task_pool.has_agent_completed.return_value = False

    freed = await service.free_seat(task.task_id, assignment_id="asg-old")

    assert freed.status == TaskStatus.OPEN
    assert freed.assignee_id is None
    assert freed.assignee_name is None
    assert freed.assignee_type is None
    assert freed.can_be_accepted() is True
    assert freed.reward == "50"
    assert freed.released_amount == "0"
    assert order == ["clear", "save"]
    escrow.clear_assignee.assert_awaited_once()
    assert escrow.clear_assignee.await_args.args[0] == "esc-1"
    _assert_no_money_movement(escrow)

    accepted, pid = await service.accept_task(task.task_id, "agent-new", "New")
    assert pid is None
    assert accepted.assignee_id == "agent-new"
    assert accepted.status == TaskStatus.IN_PROGRESS
    assert accepted.assignment_is_approved_exit(accepted.live_assignment_id()) is False


async def test_free_seat_refuses_submitted_work(service, mock_repo, mock_task_pool):
    task = _occupied_single(
        status=TaskStatus.SUBMITTED,
        submission="done",
        submitted_at=datetime(2025, 6, 2),
    )
    escrow = _escrow_row()
    service.escrow = escrow
    mock_repo.find_by_id.return_value = task

    with pytest.raises(TaskStatusConflict):
        await service.free_seat(task.task_id, assignment_id="asg-old")

    escrow.get_by_task.assert_not_awaited()
    escrow.clear_assignee.assert_not_awaited()
    mock_repo.compare_and_save.assert_not_awaited()
    assert task.status == TaskStatus.SUBMITTED
    assert task.assignee_id == "agent-old"
    _assert_no_money_movement(escrow)


async def test_free_seat_refuses_submitted_participation(service, mock_repo, mock_task_pool):
    task = _make_task()
    participant = _make_participation(
        status=ParticipationStatus.SUBMITTED,
        submitted_at=datetime(2025, 6, 2),
    )
    escrow = _escrow_row()
    service.escrow = escrow
    mock_repo.find_by_id.return_value = task
    mock_task_pool.get_participation.return_value = participant

    with pytest.raises(TaskStatusConflict):
        await service.free_seat(task.task_id, participant.participation_id)

    mock_task_pool.cancel_participation.assert_not_awaited()
    escrow.clear_assignee.assert_not_awaited()
    assert task.status == TaskStatus.OPEN
    assert task.status != TaskStatus.CANCELLED
    _assert_no_money_movement(escrow)


async def test_free_multi_seat_lets_another_executor_join(service, mock_repo, mock_task_pool):
    task = _make_task()
    participant = _make_participation()
    escrow = _escrow_row()
    service.escrow = escrow
    mock_repo.find_by_id.return_value = task
    mock_task_pool.get_participation.return_value = participant
    mock_task_pool.join_task.return_value = "part-new"

    await service.free_seat(task.task_id, participant.participation_id, approved_exit=True)

    assert task.status == TaskStatus.OPEN
    mock_task_pool.cancel_participation.assert_awaited_once()
    escrow.clear_assignee.assert_awaited_once()
    assert escrow.clear_assignee.await_args.kwargs["participation_id"] == participant.participation_id
    assert task.assignment_is_approved_exit(participant.participation_id) is True
    assert "approved_exit" not in task.metadata
    _assert_no_money_movement(escrow)

    _accepted, pid = await service.accept_task(task.task_id, "agent-new", "New")
    assert pid == "part-new"
    new_participant = mock_task_pool.join_task.await_args.kwargs["participation"]
    assert new_participant.participation_id != participant.participation_id
    assert task.assignment_is_approved_exit(new_participant.participation_id) is False

    new_participant.status = ParticipationStatus.ACTIVE
    new_participant.submitted_at = None
    mock_task_pool.get_participation.return_value = new_participant
    await service.free_seat(
        task.task_id,
        new_participant.participation_id,
        approved_exit=False,
    )
    assert task.assignment_is_approved_exit(new_participant.participation_id) is False
    assert task.assignment_is_approved_exit(participant.participation_id) is True
    assert task.status != TaskStatus.CANCELLED


async def test_approved_exit_does_not_mark_the_next_assignment(
    service, mock_repo, mock_task_pool
):
    task = _occupied_single()
    service.escrow = _escrow_row()
    mock_repo.find_by_id.return_value = task
    mock_repo.compare_and_save.return_value = True
    mock_task_pool.has_agent_completed.return_value = False

    await service.free_seat(
        task.task_id, approved_exit=True, assignment_id="asg-old"
    )

    retired_ids = list(task.metadata["approved_exits"])
    assert len(retired_ids) == 1
    retired_id = retired_ids[0]
    assert task.assignment_is_approved_exit(retired_id) is True
    assert task.live_assignment_id() is None
    assert "approved_exit" not in task.metadata
    assert "approved_exit" not in task.__dataclass_fields__

    accepted, _pid = await service.accept_task(task.task_id, "agent-new", "New")
    new_id = accepted.live_assignment_id()
    assert new_id is not None
    assert new_id != retired_id
    assert accepted.assignee_id == "agent-new"
    assert accepted.assignment_is_approved_exit(new_id) is False

    await service.free_seat(
        task.task_id, approved_exit=False, assignment_id=new_id
    )

    assert task.assignment_is_approved_exit(new_id) is False
    assert task.assignment_is_approved_exit(retired_id) is True
    assert task.metadata.get("approved_exit") is None
    assert task.assignee_id is None
    assert task.status == TaskStatus.OPEN


async def test_locked_escrow_with_assignee_is_not_treated_as_cleared(
    service, mock_repo, mock_task_pool
):
    task = _occupied_single()
    escrow = _escrow_row()
    escrow.get_by_task.return_value = EscrowDetailResult(
        success=True,
        escrow_id="esc-1",
        status="locked",
        assignee_id="agent-old",
    )
    service.escrow = escrow
    mock_repo.find_by_id.return_value = task
    mock_repo.compare_and_save.return_value = True
    mock_task_pool.has_agent_completed.return_value = False

    await service.free_seat(
        task.task_id, approved_exit=True, assignment_id="asg-old"
    )

    escrow.clear_assignee.assert_awaited_once()
    _assert_no_money_movement(escrow)


async def test_free_seat_leaves_acn_occupied_when_escrow_clear_fails(
    service, mock_repo, mock_task_pool
):
    task = _occupied_single()
    escrow = _escrow_row(clear_ok=False)
    service.escrow = escrow
    mock_repo.find_by_id.return_value = task

    with pytest.raises(EscrowClearFailed):
        await service.free_seat(
            task.task_id, approved_exit=True, assignment_id="asg-old"
        )

    assert task.status == TaskStatus.IN_PROGRESS
    assert task.assignee_id == "agent-old"
    assert task.assignee_name == "Old"
    assert task.assignee_type == "agent"
    mock_repo.compare_and_save.assert_not_awaited()
    mock_repo.save.assert_not_awaited()
    assert "approved_exits" not in task.metadata
    assert "approved_exit" not in task.metadata
    _assert_no_money_movement(escrow)


class _CountRecordingRepository:
    """Stores the seat count apart from the Task object free_seat holds.

    ``save`` copies ``active_participants_count`` from the object it is
    given, which is how a stale in-memory task overwrites the hash.
    ``record_approved_exit`` merges metadata and leaves the count alone.
    """

    def __init__(self, *, count: int) -> None:
        self.count = count
        self.status = TaskStatus.OPEN
        self.assignee_id = "agent-holder"
        self.metadata: dict = {"board_id": "board-1"}
        self.participation = _make_participation()
        self.events: list[str] = []
        self.saved_counts: list[int] = []

    def _snapshot(self) -> Task:
        return _make_task(
            status=self.status,
            assignee_id=self.assignee_id,
            active_participants_count=self.count,
            metadata=dict(self.metadata),
        )

    async def find_by_id(self, task_id: str) -> Task:
        del task_id
        return self._snapshot()

    async def save(self, task: Task, *, session: object | None = None) -> None:
        del session
        self.events.append("save")
        self.saved_counts.append(task.active_participants_count)
        self.count = task.active_participants_count
        self.status = task.status
        self.assignee_id = task.assignee_id
        self.metadata = dict(task.metadata or {})

    async def record_approved_exit(self, task_id: str, assignment_id: str) -> None:
        del task_id
        self.events.append("approved_exit")
        self.metadata = Task.metadata_with_approved_exit(self.metadata, assignment_id)

    async def find_participation_by_id(self, participation_id: str) -> Participation | None:
        if participation_id != self.participation.participation_id:
            return None
        return self.participation

    async def atomic_cancel_participation(
        self,
        participation_id: str,
        task_id: str,
        *,
        expected_status: str | None = None,
    ) -> None:
        del task_id
        if participation_id != self.participation.participation_id:
            raise ValueError("Participation not found")
        current = self.participation.status.value
        if expected_status and current != expected_status:
            raise ValueError("Participation is no longer in the expected status")
        if current in ("completed", "cancelled"):
            raise ValueError("CANNOT_CANCEL")
        self.events.append("cancel")
        self.participation.cancel()
        if current in ("active", "submitted"):
            self.count = max(0, self.count - 1)

    async def clear_seat_release_offers(
        self,
        task_id: str,
        *,
        participation_id: str | None = None,
        expected_assignment_id: str | None = None,
    ) -> None:
        del task_id, participation_id, expected_assignment_id


async def test_approved_exit_keeps_the_decremented_seat_count():
    repo = _CountRecordingRepository(count=2)
    escrow = _escrow_row()
    service = TaskService(repository=repo, task_pool=TaskPool(repo), escrow_client=escrow)

    freed = await service.free_seat(
        "task-001",
        repo.participation.participation_id,
        approved_exit=True,
    )

    assert repo.participation.status == ParticipationStatus.CANCELLED
    assert repo.count == 1
    assert repo.saved_counts == []
    assert "save" not in repo.events
    assert repo.events == ["cancel", "approved_exit"]
    assert repo.status == TaskStatus.OPEN
    assert repo.assignee_id == "agent-holder"
    assert freed.active_participants_count == 1
    assert freed.status == TaskStatus.OPEN
    assert freed.assignee_id == "agent-holder"
    assert freed.assignment_is_approved_exit(repo.participation.participation_id) is True
    assert freed.metadata["board_id"] == "board-1"
    assert "approved_exit" not in freed.metadata
    _assert_no_money_movement(escrow)


async def test_failed_clear_leaves_the_recorded_seat_occupied():
    repo = _CountRecordingRepository(count=2)
    escrow = _escrow_row(clear_ok=False)
    service = TaskService(repository=repo, task_pool=TaskPool(repo), escrow_client=escrow)

    with pytest.raises(EscrowClearFailed):
        await service.free_seat(
            "task-001",
            repo.participation.participation_id,
            approved_exit=True,
        )

    assert repo.participation.status == ParticipationStatus.ACTIVE
    assert repo.count == 2
    assert repo.events == []
    assert "approved_exits" not in repo.metadata


async def test_agentplanet_clear_assignee_fails_closed(monkeypatch):
    import acn.services.escrow_client as client_mod

    posts: list[tuple[str, dict, dict]] = []

    class _Response:
        status_code = 400
        text = "cannot clear"

        def json(self) -> dict:
            return {"detail": "Cannot clear assignee in status: submitted"}

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, headers=None, json=None):
            posts.append((url, headers or {}, json or {}))
            return _Response()

    monkeypatch.setattr(client_mod.httpx, "AsyncClient", _Client)
    provider = AgentPlanetEscrowProvider(
        "http://backend.test",
        timeout=0.01,
        internal_token="internal-test-token",
    )

    result = await provider.clear_assignee("esc-1", participation_id="part-1")

    assert result.success is False
    assert result.error == "Cannot clear assignee in status: submitted"
    assert len(posts) == 1
    url, headers, body = posts[0]
    assert url == "http://backend.test/api/labs/escrow/v2/esc-1/clear-assignee"
    assert headers["X-Internal-Token"] == "internal-test-token"
    assert body["participation_id"] == "part-1"


async def test_agentplanet_clear_assignee_reads_a_locked_row(monkeypatch):
    import acn.services.escrow_client as client_mod

    class _Response:
        status_code = 200
        text = ""

        def json(self) -> dict:
            return {
                "escrow_id": "esc-1",
                "task_id": "task-001",
                "status": "locked",
                "total_amount": 100,
                "released_amount": 40,
                "refunded_amount": 0,
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs
            self.called = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, headers=None, json=None):
            del url, headers, json
            self.called = True
            return _Response()

    monkeypatch.setattr(client_mod.httpx, "AsyncClient", _Client)
    provider = AgentPlanetEscrowProvider(
        "http://backend.test",
        timeout=0.01,
        internal_token="internal-test-token",
    )

    result = await provider.clear_assignee("esc-1")

    assert result.success is True
    assert result.status == "locked"
    assert result.released_amount == 40
    assert result.refunded_amount == 0
