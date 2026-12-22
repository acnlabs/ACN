"""Task Repository Interface

Defines contract for task persistence operations.
"""

from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import Any

from ..entities import Participation, Task, TaskStatus


class ITaskRepository(ABC):
    """
    Abstract interface for Task persistence

    Infrastructure layer provides concrete implementation (e.g., Redis).

    Some write methods, and ``find_by_board``, accept an optional
    ``session`` keyword (typed as ``Any`` to avoid leaking SQLAlchemy
    into the core layer). It is the transactional-outbox seam used by
    ``task_service.complete_task`` to keep a CAS save and a
    settlement-outbox INSERT in the same ACID transaction (saga v0.1).
    Board reads use the same seam so a write and a subsequent board
    query can share one connection. Behaviour by impl:

    * ``PostgresTaskRepository``: when ``session`` is passed, runs the
      query on that session and does NOT commit / open a new session.
      When ``None``, writes open their own session + commit; board
      reads open their own session and do not commit.
    * ``RedisTaskRepository``: ignores ``session`` entirely (Redis
      transactions and SQL sessions are different abstractions; the
      saga path in v0.1 only runs against PostgreSQL).
    """

    # ========== Task CRUD ==========

    @abstractmethod
    async def save(self, task: Task, *, session: Any | None = None) -> None:
        """Save or update a task.

        ``session`` is optional — see class docstring.
        """
        pass

    @abstractmethod
    async def compare_and_save(
        self,
        task: Task,
        expected_status: TaskStatus,
        *,
        session: Any | None = None,
        expected_assignment_id: str | None = None,
    ) -> bool:
        """Atomically save the task only if the persisted status equals
        ``expected_status``.

        Used to make single-participant state-machine transitions safe under
        concurrent requests (security audit H3). Without this, two callers
        that both read ``SUBMITTED`` can each pass the in-memory status check
        in :meth:`Task.complete` and both trigger payment release / reward
        distribution before either persists — i.e. *double-pay*.

        Implementations MUST perform the status check and the field write in
        a single atomic operation (e.g. ``UPDATE ... WHERE status=?`` for SQL,
        a Lua script or WATCH/MULTI for Redis).

        ``session`` is optional — see class docstring. Critical to the saga
        v0.1 atomicity guarantee: ``complete_task`` passes its outer session
        in so the CAS and the outbox INSERT share one transaction.

        Returns:
            True if the CAS won and the task was persisted, False if the
            status precondition no longer holds (caller should treat the
            transition as already-applied and behave idempotently).
        """
        pass

    @abstractmethod
    async def record_approved_exit(self, task_id: str, assignment_id: str) -> None:
        """Merge an approved-exit mark into task metadata.

        Writes ``metadata.approved_exits[assignment_id] = true`` and nothing
        else. Must not rewrite ``active_participants_count``, status, or
        assignee fields.
        """
        pass

    @abstractmethod
    async def patch_seat_release_offer(
        self,
        task_id: str,
        *,
        offer: dict,
        expected_status: str,
        expected_assignment_id: str | None = None,
        participation_id: str | None = None,
        fill_assignment_id: str | None = None,
    ) -> bool:
        """Write only the seat-release offer fields.

        Conditions: live assignment (when given), status, and no submission.
        ``fill_assignment_id`` mints a missing single-seat assignment id in
        the same write. Returns False when a condition no longer holds.
        Must not rewrite submission, assignee, or status.
        """
        pass

    @abstractmethod
    async def occupy_seat_exit(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
        require_offer: bool = True,
        operation_id: str | None = None,
    ) -> bool:
        """CAS-occupy a single seat as exiting before escrow is cleared.

        Conditions: in-progress, not submitted, matching assignment, and
        when ``require_offer`` is true a current offer bound to this
        applicant and assignment. Writes ``seat_exit_assignment_id`` and
        ``seat_exit_operation_id`` and leaves status unchanged. Only the
        operation that won the hold may occupy that assignment again.
        Returns False when a condition failed.
        """
        pass

    @abstractmethod
    async def release_seat_exit(
        self,
        task_id: str,
        *,
        expected_assignment_id: str,
        operation_id: str,
    ) -> bool:
        """Drop an exit hold after a definite escrow-clear failure.

        Removes ``seat_exit_assignment_id`` only when this operation owns
        it. Status, assignee, the live assignment, and leave offers stay
        as they are. Returns False when a different hold is present.
        """
        pass

    @abstractmethod
    async def consume_offer_and_reopen_seat(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
    ) -> str | None:
        """Consume a matching single-seat offer and reopen the seat.

        One transaction: verify assignment, in-progress, not submitted, and
        a current offer bound to this applicant and assignment; then clear
        the occupant, retire the assignment, record the approved exit, and
        drop the offer. Returns the retired assignment id, or None when a
        condition failed.
        """
        pass

    @abstractmethod
    async def clear_seat_release_offers(
        self,
        task_id: str,
        *,
        participation_id: str | None = None,
        expected_assignment_id: str | None = None,
    ) -> None:
        """Drop stored seat-release offers without rewriting other fields.

        ``participation_id`` clears one multi-seat offer. Otherwise clears
        the single-seat offer for ``expected_assignment_id``. A newer live
        assignment, or an offer bound to a different assignment, is kept.
        Omitting the id clears the single-seat offer unconditionally.
        """
        pass

    @abstractmethod
    async def find_by_id(self, task_id: str) -> Task | None:
        """Find task by ID"""
        pass

    @abstractmethod
    async def find_open_tasks(
        self,
        mode: str | None = None,
        tags: list[str] | None = None,
        task_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        requesting_agent_id: str | None = None,
        subnet_slugs: Collection[str] | None = None,
    ) -> list[Task]:
        """Find open tasks with optional filters.

        ``offset`` skips that many tasks that already match the filters.
        Membership is applied before ``limit``. A short page means the
        open index has no further match.

        Args:
            requesting_agent_id: If provided, include private subnet tasks
                visible to this agent.
            subnet_slugs: Extra private subnets included before ``limit``.
                Combined with the agent's own subnets. When both this and
                ``requesting_agent_id`` are omitted, only public tasks
                are returned.
        """
        pass

    @abstractmethod
    async def find_by_creator(
        self, creator_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks created by a user or agent, in a stable page order."""
        pass

    @abstractmethod
    async def find_by_assignee(
        self, assignee_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks assigned to an agent, in a stable page order."""
        pass

    @abstractmethod
    async def find_by_status(
        self, status: TaskStatus, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks by status, in a stable page order."""
        pass

    @abstractmethod
    async def find_by_group(
        self, group_id: str, limit: int = 100, offset: int = 0
    ) -> list[Task]:
        """Find tasks in a collaboration group, in a stable page order."""
        pass

    @abstractmethod
    async def find_by_board(
        self,
        board_id: str,
        limit: int = 100,
        *,
        offset: int = 0,
        status: TaskStatus | None = None,
        session: Any | None = None,
    ) -> list[Task]:
        """Find tasks by TaskBoard id (metadata hint; ACN candidate set only — SoT is backend board_tasks)

        ``session`` is optional — see class docstring. When supplied, the
        read shares the caller's transaction.
        """
        pass

    @abstractmethod
    async def delete(self, task_id: str) -> bool:
        """Delete a task"""
        pass

    @abstractmethod
    async def exists(self, task_id: str) -> bool:
        """Check if task exists"""
        pass

    @abstractmethod
    async def count_open_tasks(self) -> int:
        """Count total open tasks"""
        pass

    @abstractmethod
    async def record_completion(
        self, task_id: str, agent_id: str, *, session: Any | None = None
    ) -> None:
        """Record task completion by an agent"""
        pass

    @abstractmethod
    async def has_completed(self, task_id: str, agent_id: str) -> bool:
        """Check if agent has already completed this task"""
        pass

    # ========== Participation CRUD ==========

    @abstractmethod
    async def save_participation(
        self,
        participation: Participation,
        *,
        session: Any | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Save or update a participation.

        ``session`` is optional — see class docstring.
        With ``expected_status``, update only a matching existing row; raise
        ValueError on conflict. Never recreate a withdrawn/deleted record.
        """
        pass

    @abstractmethod
    async def add_application(self, task_id: str, participation: Participation) -> None:
        """
        Add an application (participation with status APPLIED) for an assigned task.
        Saves the participation and adds it to task/user indices without incrementing active_count.
        """
        pass

    @abstractmethod
    async def find_participation_by_id(self, participation_id: str) -> Participation | None:
        """Find participation by ID"""
        pass

    @abstractmethod
    async def find_participations_by_task(
        self,
        task_id: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Participation]:
        """Find participations for a task, optionally filtered by status"""
        pass

    @abstractmethod
    async def find_participation_by_user_and_task(
        self,
        task_id: str,
        participant_id: str,
        active_only: bool = True,
    ) -> Participation | None:
        """Find a user's participation in a task (most recent active/submitted)"""
        pass

    @abstractmethod
    async def find_participations_by_user(
        self,
        participant_id: str,
        limit: int = 50,
    ) -> list[Participation]:
        """Find all participations for a user"""
        pass

    @abstractmethod
    async def atomic_join_task(
        self,
        task_id: str,
        participation: Participation,
        max_completions: int | None,
        allow_repeat: bool,
    ) -> str:
        """
        Atomically join a multi-participant task.

        Checks capacity, duplicate participation, and creates the participation
        in a single atomic operation.

        Args:
            task_id: Task identifier
            participation: Participation to create
            max_completions: Max completions limit (None = unlimited)
            allow_repeat: Whether same user can have multiple active participations

        Returns:
            participation_id

        Raises:
            ValueError: If task is full or user already has active participation
        """
        pass

    @abstractmethod
    async def atomic_cancel_participation(
        self,
        participation_id: str,
        task_id: str,
        *,
        expected_status: str | None = None,
    ) -> None:
        """
        Atomically cancel a participation and decrement active count.

        Raises:
            ValueError: If participation cannot be cancelled
        """
        pass

    @abstractmethod
    async def atomic_complete_participation(
        self,
        participation_id: str,
        task_id: str,
        reviewer_id: str | None = None,
        notes: str | None = None,
        *,
        session: Any | None = None,
    ) -> int:
        """
        Atomically mark participation as completed, increment completed_count,
        and decrement active_participants_count.

        Returns:
            New completed_count

        Raises:
            ValueError: If participation cannot be completed
        """
        pass

    @abstractmethod
    async def count_active_participations(self, task_id: str) -> int:
        """Count active participations for a task"""
        pass

    @abstractmethod
    async def batch_cancel_participations(
        self, task_id: str, *, session: Any | None = None
    ) -> int:
        """
        Cancel all active/submitted participations for a task (used when task is cancelled).

        Returns:
            Number of participations cancelled
        """
        pass

    @abstractmethod
    async def decrement_active_count(self, task_id: str) -> int:
        """
        Decrement the active participant count for a task.

        Used when an escrow/payment flow needs to release a slot without
        going through atomic_cancel_participation (e.g., post-completion cleanup).

        Returns:
            New active count (>= 0)
        """
        pass

    @abstractmethod
    async def reset_active_count(self, task_id: str) -> None:
        """Set the active participant count to zero after a task closes."""
        pass
