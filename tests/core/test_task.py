"""Unit Tests for Task & Participation Entities

Tests pure business logic for multi-participant task support,
including Participation lifecycle, Task.can_join(), and orthogonal boolean fields.
"""

from datetime import UTC, datetime, timedelta

import pytest

from acn.core.entities.task import (
    Participation,
    ParticipationStatus,
    Task,
    TaskStatus,
)

# ============================================================================
# Helpers
# ============================================================================


def _make_task(**overrides) -> Task:
    """Factory for a minimal valid Task"""
    defaults = {
        "task_id": "task-001",
        "creator_type": "human",
        "creator_id": "creator-001",
        "creator_name": "Alice",
        "title": "Test Task",
        "description": "A test task",
        "reward": "100",
    }
    defaults.update(overrides)
    return Task(**defaults)


def _make_participation(**overrides) -> Participation:
    """Factory for a minimal valid Participation"""
    defaults = {
        "participation_id": "part-001",
        "task_id": "task-001",
        "participant_id": "agent-001",
        "participant_name": "Bot-1",
        "participant_type": "agent",
    }
    defaults.update(overrides)
    return Participation(**defaults)


# ============================================================================
# Participation Entity Tests
# ============================================================================


class TestParticipation:
    """Test Participation domain entity"""

    def test_creation_defaults(self):
        """Test creating a participation with defaults"""
        p = _make_participation()

        assert p.participation_id == "part-001"
        assert p.task_id == "task-001"
        assert p.participant_id == "agent-001"
        assert p.status == ParticipationStatus.ACTIVE
        assert p.submission is None
        assert p.completed_at is None

    # ── Submit ──

    def test_submit_from_active(self):
        """ACTIVE → SUBMITTED on submit"""
        p = _make_participation()
        p.submit("Here is my work", [{"url": "https://example.com/file"}])

        assert p.status == ParticipationStatus.SUBMITTED
        assert p.submission == "Here is my work"
        assert len(p.submission_artifacts) == 1
        assert p.submitted_at is not None

    def test_submit_from_wrong_status_raises(self):
        """Cannot submit when not ACTIVE"""
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        with pytest.raises(ValueError, match="Cannot submit"):
            p.submit("work")

    # ── Complete ──

    def test_complete_from_submitted(self):
        """SUBMITTED → COMPLETED on complete"""
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        p.complete(reviewer_id="reviewer-1", notes="LGTM")

        assert p.status == ParticipationStatus.COMPLETED
        assert p.reviewed_by == "reviewer-1"
        assert p.review_notes == "LGTM"
        assert p.completed_at is not None

    def test_complete_from_wrong_status_raises(self):
        """Cannot complete when not SUBMITTED"""
        p = _make_participation(status=ParticipationStatus.ACTIVE)
        with pytest.raises(ValueError, match="Cannot complete"):
            p.complete()

    # ── Reject ──

    def test_reject_from_submitted(self):
        """SUBMITTED → REJECTED on reject"""
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        p.reject(reviewer_id="reviewer-1", reason="Incomplete")

        assert p.status == ParticipationStatus.REJECTED
        assert p.rejection_reason == "Incomplete"
        assert p.rejected_at is not None

    def test_reject_from_wrong_status_raises(self):
        """Cannot reject when not SUBMITTED"""
        p = _make_participation(status=ParticipationStatus.ACTIVE)
        with pytest.raises(ValueError, match="Cannot reject"):
            p.reject()

    # ── Cancel ──

    def test_cancel_from_active(self):
        """ACTIVE → CANCELLED on cancel"""
        p = _make_participation()
        p.cancel()

        assert p.status == ParticipationStatus.CANCELLED
        assert p.cancelled_at is not None

    def test_cancel_from_submitted(self):
        """SUBMITTED → CANCELLED (e.g. creator cancels task)"""
        p = _make_participation(status=ParticipationStatus.SUBMITTED)
        p.cancel()
        assert p.status == ParticipationStatus.CANCELLED

    def test_cancel_from_rejected(self):
        """REJECTED → CANCELLED (withdraw after rejection)"""
        p = _make_participation(status=ParticipationStatus.REJECTED)
        p.cancel()
        assert p.status == ParticipationStatus.CANCELLED

    def test_cancel_completed_raises(self):
        """Cannot cancel COMPLETED participation"""
        p = _make_participation(status=ParticipationStatus.COMPLETED)
        with pytest.raises(ValueError, match="Cannot cancel"):
            p.cancel()

    def test_cancel_already_cancelled_raises(self):
        """Cannot cancel CANCELLED participation"""
        p = _make_participation(status=ParticipationStatus.CANCELLED)
        with pytest.raises(ValueError, match="Cannot cancel"):
            p.cancel()

    # ── Resubmit ──

    def test_resubmit_from_rejected(self):
        """REJECTED → SUBMITTED on resubmit"""
        p = _make_participation(
            status=ParticipationStatus.REJECTED,
            rejection_reason="Incomplete",
            rejected_at=datetime(2025, 1, 1),
            reviewed_by="reviewer-1",
        )
        p.resubmit("Updated work")

        assert p.status == ParticipationStatus.SUBMITTED
        assert p.submission == "Updated work"
        assert p.rejection_reason is None
        assert p.rejected_at is None
        assert p.reviewed_by is None

    def test_resubmit_from_wrong_status_raises(self):
        """Cannot resubmit when not REJECTED"""
        p = _make_participation(status=ParticipationStatus.ACTIVE)
        with pytest.raises(ValueError, match="Cannot resubmit"):
            p.resubmit("work")

    # ── Full Lifecycle ──

    def test_full_lifecycle_happy_path(self):
        """active → submitted → completed"""
        p = _make_participation()

        p.submit("My work")
        assert p.status == ParticipationStatus.SUBMITTED

        p.complete(reviewer_id="r1")
        assert p.status == ParticipationStatus.COMPLETED

    def test_full_lifecycle_reject_resubmit(self):
        """active → submitted → rejected → resubmitted → completed"""
        p = _make_participation()

        p.submit("First attempt")
        p.reject(reason="Missing docs")
        assert p.status == ParticipationStatus.REJECTED

        p.resubmit("Second attempt with docs")
        assert p.status == ParticipationStatus.SUBMITTED

        p.complete()
        assert p.status == ParticipationStatus.COMPLETED

    def test_full_lifecycle_cancel(self):
        """active → cancelled"""
        p = _make_participation()
        p.cancel()
        assert p.status == ParticipationStatus.CANCELLED

    # ── Serialization ──

    def test_to_dict(self):
        """Test participation serialization"""
        p = _make_participation()
        d = p.to_dict()

        assert d["participation_id"] == "part-001"
        assert d["task_id"] == "task-001"
        assert d["participant_id"] == "agent-001"
        assert d["status"] == "active"
        assert d["submission"] is None
        assert d["completed_at"] is None

    def test_from_dict_round_trip(self):
        """Test dict → Participation → dict round trip"""
        original = _make_participation()
        original.submit("work")
        original.complete(reviewer_id="r1", notes="ok")

        d = original.to_dict()
        restored = Participation.from_dict(d)

        assert restored.participation_id == original.participation_id
        assert restored.status == ParticipationStatus.COMPLETED
        assert restored.submission == "work"
        assert restored.reviewed_by == "r1"
        assert restored.completed_at is not None

    def test_new_id_is_unique(self):
        """Each call to new_id() returns a unique UUID"""
        ids = {Participation.new_id() for _ in range(100)}
        assert len(ids) == 100


# ============================================================================
# Task Entity — Multi-Participant Tests
# ============================================================================


class TestTaskMultiParticipant:
    """Test Task multi-participant support via max_participants field"""

    # ── _is_multi() ──

    def test_single_participant_not_multi(self):
        """Default task (max_participants=1) is not multi"""
        t = _make_task()
        assert t._is_multi() is False

    def test_fixed_multi_participant(self):
        """max_participants > 1 is multi"""
        t = _make_task(max_participants=5)
        assert t._is_multi() is True

    def test_unlimited_bounty_is_multi(self):
        """max_participants=None (bounty) is multi"""
        t = _make_task(max_participants=None)
        assert t._is_multi() is True

    # ── can_join() ──

    def test_can_join_multi_open(self):
        """Multi-participant OPEN task allows joining"""
        t = _make_task(max_participants=10)
        assert t.can_join() is True

    def test_can_join_not_multi(self):
        """Single-participant task cannot be joined"""
        t = _make_task(max_participants=1)
        assert t.can_join() is False

    def test_can_join_non_open_status(self):
        """Cannot join a task that's not OPEN"""
        t = _make_task(max_participants=5, status=TaskStatus.CANCELLED)
        assert t.can_join() is False

    def test_can_join_at_capacity(self):
        """Cannot join when completed + active >= max_participants"""
        t = _make_task(
            max_participants=5,
            completed_count=3,
            active_participants_count=2,
        )
        assert t.can_join() is False

    def test_can_join_under_capacity(self):
        """Can join when completed + active < max_participants"""
        t = _make_task(
            max_participants=5,
            completed_count=2,
            active_participants_count=1,
        )
        assert t.can_join() is True

    def test_can_join_unlimited(self):
        """Can always join when max_participants is None (unlimited/bounty)"""
        t = _make_task(
            max_participants=None,
            completed_count=999,
            active_participants_count=100,
        )
        assert t.can_join() is True

    # ── can_be_accepted() delegates to can_join() for multi ──

    def test_can_be_accepted_delegates_to_can_join(self):
        """For multi-participant tasks, can_be_accepted() uses can_join()"""
        t = _make_task(max_participants=10)
        assert t.can_be_accepted() is True

        t.status = TaskStatus.CANCELLED
        assert t.can_be_accepted() is False

    # ── to_dict() includes new fields ──

    def test_to_dict_multi_participant_fields(self):
        """to_dict() includes orthogonal participation control fields"""
        t = _make_task(
            max_participants=10,
            allow_repeat_by_same=True,
            active_participants_count=3,
            completed_count=2,
        )
        d = t.to_dict()

        assert d["max_participants"] == 10
        assert d["allow_repeat_by_same"] is True
        assert d["active_participants_count"] == 3
        assert d["completed_count"] == 2


# ============================================================================
# Task Entity — Orthogonal Boolean Fields
# ============================================================================


class TestTaskOrthogonalFields:
    """Test the new orthogonal boolean field design"""

    def test_default_values(self):
        """Verify sensible defaults for all boolean fields"""
        t = _make_task()
        assert t.require_join_approval is False
        assert t.auto_approve is False
        assert t.allow_repeat_by_same is False
        assert t.use_escrow is False
        assert t.max_participants == 1

    def test_bounty_preset_equivalent(self):
        """Bounty: max_participants=None, auto_approve=True"""
        t = _make_task(max_participants=None, auto_approve=True)
        assert t._is_multi() is True
        assert t.auto_approve is True

    def test_join_approval_single(self):
        """Single task with join approval"""
        t = _make_task(require_join_approval=True)
        assert t.require_join_approval is True
        assert t._is_multi() is False  # still single participant

    def test_use_escrow_flag(self):
        """use_escrow is stored and retrievable"""
        t = _make_task(use_escrow=True)
        assert t.use_escrow is True


# ============================================================================
# Task Entity — Existing Behavior (Sanity)
# ============================================================================


class TestTaskBasic:
    """Sanity checks for existing Task behavior"""

    def test_create_valid_task(self):
        t = _make_task()
        assert t.task_id == "task-001"
        assert t.status == TaskStatus.OPEN

    def test_validation_empty_id(self):
        with pytest.raises(ValueError, match="task_id cannot be empty"):
            _make_task(task_id="")

    def test_validation_empty_title(self):
        with pytest.raises(ValueError, match="title cannot be empty"):
            _make_task(title="")

    def test_validation_empty_creator(self):
        with pytest.raises(ValueError, match="creator_id cannot be empty"):
            _make_task(creator_id="")

    def test_accept_single_participant(self):
        """Single-participant accept flow"""
        t = _make_task()
        t.accept("agent-1", "Bot-1")
        assert t.status == TaskStatus.IN_PROGRESS
        assert t.assignee_id == "agent-1"

    def test_unfinished_seat_releases_without_pay(self):
        t = _make_task()
        t.accept("agent-1", "Bot-1")
        t.offer_seat_release()
        previous = t.confirm_seat_release()
        assert previous == "agent-1"
        assert t.status == TaskStatus.OPEN
        assert t.assignee_id is None
        assert t.metadata["seat_releases"] == ["agent-1"]

    def test_taken_seat_can_be_cancelled_before_the_deadline(self):
        t = _make_task(deadline=datetime.now(UTC) + timedelta(days=1))
        t.accept("agent-1", "Bot-1")
        t.cancel()
        assert t.status == TaskStatus.CANCELLED
        t = _make_task(deadline=datetime.now(UTC) + timedelta(days=1))
        t.accept("agent-1", "Bot-1")
        t.offer_seat_release()
        t.cancel()
        assert t.status == TaskStatus.CANCELLED

    def test_a_submission_cannot_be_cancelled(self):
        t = _make_task(deadline=datetime.now(UTC) + timedelta(days=1))
        t.accept("agent-1", "Bot-1")
        t.submit("done")
        t.deadline = datetime.now(UTC) - timedelta(minutes=1)
        assert t.submission_cancel_blocked() is True
        t.reject(reviewer_id="creator-001")
        assert t.submission_cancel_blocked() is False
        assert t.rejected_cancel_blocked() is False
        t.deadline = datetime.now(UTC) + timedelta(days=1)
        assert t.rejected_cancel_blocked() is True
        t.max_resubmit_attempts = 0
        assert t.rejected_cancel_blocked() is False

    def test_an_unsubmitted_seat_cannot_be_delivered_after_the_deadline(self):
        t = _make_task(deadline=datetime.now(UTC) - timedelta(minutes=1))
        t.accept("agent-1", "Bot-1")
        with pytest.raises(ValueError, match="deadline has passed"):
            t.submit("late")

    def test_a_rejected_seat_cannot_be_delivered_after_the_deadline(self):
        t = _make_task(deadline=datetime.now(UTC) + timedelta(days=1))
        t.accept("agent-1", "Bot-1")
        t.submit("done")
        t.reject(reviewer_id="creator-001")
        t.resubmit("fixed")
        assert t.status == TaskStatus.SUBMITTED
        t.reject(reviewer_id="creator-001")
        t.deadline = datetime.now(UTC) - timedelta(minutes=1)
        with pytest.raises(ValueError, match="deadline has passed"):
            t.resubmit("too late")

    def test_taken_seat_can_be_cancelled_after_the_deadline(self):
        t = _make_task(deadline=datetime.now(UTC) - timedelta(minutes=1))
        t.accept("agent-1", "Bot-1")
        t.cancel()
        assert t.status == TaskStatus.CANCELLED

    def test_a_rejected_seat_can_be_left_for_the_next_person(self):
        t = _make_task(deadline=datetime.now(UTC) + timedelta(days=1))
        t.accept("agent-1", "Bot-1")
        t.submit("done")
        t.reject(reviewer_id="creator-001")
        t.resubmit_count = 1
        t.offer_seat_release()
        previous = t.confirm_seat_release()
        assert previous == "agent-1"
        assert t.status == TaskStatus.OPEN
        assert t.assignee_id is None
        assert t.submission is None
        assert t.resubmit_count == 0
        assert t.metadata["seat_releases"] == ["agent-1"]

    def test_submitted_seat_cannot_be_released(self):
        t = _make_task()
        t.accept("agent-1", "Bot-1")
        t.submit("done")
        with pytest.raises(ValueError, match="cannot be released"):
            t.offer_seat_release()

    def test_submit_then_complete(self):
        """Standard single-participant lifecycle"""
        t = _make_task()
        t.accept("agent-1", "Bot-1")
        t.submit("My work")
        assert t.status == TaskStatus.SUBMITTED

        t.complete(reviewer_id="reviewer-1")
        assert t.status == TaskStatus.COMPLETED
        assert t.completed_count == 1

    def test_submit_then_reject(self):
        """Reject submission"""
        t = _make_task()
        t.accept("agent-1", "Bot-1")
        t.submit("Bad work")
        t.reject(reviewer_id="r1", notes="Not acceptable")
        assert t.status == TaskStatus.REJECTED

    def test_cancel_task(self):
        """Cancel an open task"""
        t = _make_task()
        t.cancel()
        assert t.status == TaskStatus.CANCELLED

    def test_cancel_completed_raises(self):
        """Cannot cancel completed task"""
        t = _make_task()
        t.accept("a1", "Bot")
        t.submit("w")
        t.complete()
        with pytest.raises(ValueError, match="Cannot cancel completed"):
            t.cancel()

    def test_from_dict_round_trip(self):
        """Task dict → from_dict → to_dict round trip"""
        original = _make_task(
            max_participants=5,
            allow_repeat_by_same=True,
            auto_approve=True,
            use_escrow=True,
        )
        d = original.to_dict()
        restored = Task.from_dict(d)

        assert restored.task_id == original.task_id
        assert restored.max_participants == 5
        assert restored.allow_repeat_by_same is True
        assert restored.auto_approve is True
        assert restored.use_escrow is True
