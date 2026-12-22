"""Task Pool

High-level abstraction for the ACN Task Pool.
Provides simplified interface for agents to discover and work on tasks.
"""

from typing import Any

import structlog

from ..core.entities import Participation, Task
from ..core.interfaces import ITaskRepository

logger = structlog.get_logger()


class TaskPool:
    """
    Task Pool - Central hub for task discovery and management

    The Task Pool provides a simplified interface for:
    - Agents to discover available tasks (pull model)
    - Filtering tasks by tags, mode, type
    - Tracking task completions

    This is a "pull" model where agents actively query for tasks.
    Future: Could add push notifications via BroadcastService.
    """

    def __init__(self, repository: ITaskRepository):
        """
        Initialize Task Pool

        Args:
            repository: Task repository for persistence
        """
        self.repository = repository

    async def add(self, task: Task) -> Task:
        """
        Add a task to the pool

        Args:
            task: Task to add

        Returns:
            Added task
        """
        await self.repository.save(task)
        logger.info(
            "task_added_to_pool",
            task_id=task.task_id,
            max_participants=task.max_participants,
            title=task.title,
        )
        return task

    async def remove(self, task_id: str) -> bool:
        """
        Remove a task from the pool

        Args:
            task_id: Task identifier

        Returns:
            True if removed, False if not found
        """
        success = await self.repository.delete(task_id)
        if success:
            logger.info("task_removed_from_pool", task_id=task_id)
        return success

    async def get(self, task_id: str) -> Task | None:
        """
        Get a task by ID

        Args:
            task_id: Task identifier

        Returns:
            Task or None
        """
        return await self.repository.find_by_id(task_id)

    async def get_open_tasks(
        self,
        mode: str | None = None,
        tags: list[str] | None = None,
        task_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
        requesting_agent_id: str | None = None,
    ) -> list[Task]:
        """
        Get open tasks from the pool

        Args:
            mode: Filter by task mode (open/assigned)
            tags: Filter by agent's tags (returns tasks the agent can do)
            task_type: Filter by task type
            limit: Maximum number of tasks to return
            offset: Pagination offset

        Returns:
            List of matching open tasks
        """
        return await self.repository.find_open_tasks(
            mode=mode,
            tags=tags,
            task_type=task_type,
            limit=limit,
            offset=offset,
            requesting_agent_id=requesting_agent_id,
        )

    async def find_tasks_for_agent(
        self,
        agent_tags: list[str],
        limit: int = 20,
    ) -> list[Task]:
        """
        Find tasks suitable for an agent based on their tags.

        The tag filter is pushed down to the repository so there is
        exactly one filtering layer instead of two. The previous
        implementation did ``find_open_tasks(limit=limit*2)`` and then
        re-filtered in Python; the 2× was a hedge against tag filter
        dropping the first page, but it doubled the per-call cost
        (ZREVRANGE pulls twice as many IDs → twice as many HGETALL
        round-trips against Redis) and still didn't guarantee filling
        ``limit``.

        Note: ``find_open_tasks`` currently still does the tag match in
        Python, just on the repository side. A true Redis tag index
        (SET per tag, ZINTERSTORE across selected tags) is the next
        step and is tracked in docs/BACKLOG.md. This commit only
        removes the duplicated filtering pass.

        Return contract is "up to ``limit`` tasks"; a single page may
        legitimately return fewer when tag matches are sparse.

        Args:
            agent_tags: Agent's tag list
            limit: Maximum number of tasks to return

        Returns:
            List of matching tasks (length <= limit).
        """
        return await self.repository.find_open_tasks(
            tags=agent_tags,
            limit=limit,
        )

    async def count_open(self) -> int:
        """
        Count open tasks in the pool

        Returns:
            Number of open tasks
        """
        return await self.repository.count_open_tasks()

    async def has_agent_completed(self, task_id: str, agent_id: str) -> bool:
        """
        Check if an agent has already completed a task

        Useful for repeatable tasks to check agent's completion history.

        Args:
            task_id: Task identifier
            agent_id: Agent identifier

        Returns:
            True if agent has completed this task
        """
        return await self.repository.has_completed(task_id, agent_id)

    async def record_completion(
        self, task_id: str, agent_id: str, *, session: Any | None = None
    ) -> None:
        """
        Record that an agent completed a task

        Args:
            task_id: Task identifier
            agent_id: Agent identifier
        """
        await self.repository.record_completion(task_id, agent_id, session=session)
        logger.info(
            "task_completion_recorded",
            task_id=task_id,
            agent_id=agent_id,
        )

    # ========== Participation Operations ==========

    async def join_task(
        self,
        task_id: str,
        participation: Participation,
        max_completions: int | None,
        allow_repeat: bool,
    ) -> str:
        """
        Atomically join a multi-participant task.

        Returns:
            participation_id
        """
        pid = await self.repository.atomic_join_task(
            task_id=task_id,
            participation=participation,
            max_completions=max_completions,
            allow_repeat=allow_repeat,
        )
        logger.info(
            "participant_joined_task",
            task_id=task_id,
            participation_id=pid,
            participant_id=participation.participant_id,
        )
        return pid

    async def cancel_participation(
        self,
        participation_id: str,
        task_id: str,
        *,
        expected_status: str | None = None,
    ) -> None:
        """Cancel a participation"""
        await self.repository.atomic_cancel_participation(
            participation_id, task_id, expected_status=expected_status
        )
        logger.info(
            "participation_cancelled",
            task_id=task_id,
            participation_id=participation_id,
        )

    async def complete_participation(
        self,
        participation_id: str,
        task_id: str,
        reviewer_id: str | None = None,
        notes: str | None = None,
        *,
        session: Any | None = None,
    ) -> int:
        """Complete a participation and return new completed_count"""
        new_count = await self.repository.atomic_complete_participation(
            participation_id=participation_id,
            task_id=task_id,
            reviewer_id=reviewer_id,
            notes=notes,
            session=session,
        )
        logger.info(
            "participation_completed",
            task_id=task_id,
            participation_id=participation_id,
            new_completed_count=new_count,
        )
        return new_count

    async def get_participation(self, participation_id: str) -> Participation | None:
        """Get participation by ID"""
        return await self.repository.find_participation_by_id(participation_id)

    async def get_user_participation(
        self,
        task_id: str,
        participant_id: str,
        active_only: bool = True,
    ) -> Participation | None:
        """Get a user's participation in a task"""
        return await self.repository.find_participation_by_user_and_task(
            task_id=task_id,
            participant_id=participant_id,
            active_only=active_only,
        )

    async def get_task_participations(
        self,
        task_id: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Participation]:
        """Get participations for a task"""
        return await self.repository.find_participations_by_task(
            task_id=task_id,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def batch_cancel_participations(
        self, task_id: str, *, session: Any | None = None
    ) -> int:
        """Cancel all active participations for a task"""
        count = await self.repository.batch_cancel_participations(
            task_id, session=session
        )
        logger.info(
            "participations_batch_cancelled",
            task_id=task_id,
            cancelled_count=count,
        )
        return count

    async def count_active_participations(self, task_id: str) -> int:
        """Count active participations"""
        return await self.repository.count_active_participations(task_id)

    async def get_stats(self) -> dict:
        """
        Get task pool statistics

        Returns:
            Dictionary with pool statistics
        """
        open_count = await self.count_open()

        return {
            "total_open": open_count,
        }
