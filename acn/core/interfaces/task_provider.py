"""Task provider interface.

ACN defines how a task engine is called. The selected provider keeps the
seat and the state. This interface has no lock, release, or refund: those
stay on ``IEscrowProvider`` and on the provider's own existing money path.

``parent_task_id`` is the parent link. ``board_id`` is the board the task
belongs to. Depth limit and cycle detection are not decided here.
``group_id`` remains the flat collaboration group.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from pydantic import BaseModel, Field


class TaskProviderError(Exception):
    """The selected provider rejected or could not complete a task call."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TaskCaller(BaseModel):
    """Who is performing the call. Forwarded to the provider. Not a wallet."""

    authorization: str | None = None


class TaskDraft(BaseModel):
    """Fields a provider needs to open a task.

    ``reward`` is the bounty figure the provider records. This model does
    not lock it.
    """

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    deadline_hours: int = Field(ge=1, le=2160)
    reward: str
    max_participants: int | None = 1
    completion_mode: str = "independent"
    auto_approve: bool = False
    task_type: str = "general"
    required_tags: list[str] = Field(default_factory=list)
    require_join_approval: bool = False
    allow_repeat_by_same: bool = False
    group_id: str | None = None
    board_id: str | None = None
    parent_task_id: str | None = None
    metadata: dict | None = None


class TaskView(BaseModel):
    """Task record returned by a provider. Money fields are not part of this view."""

    task_id: str
    title: str = ""
    description: str = ""
    status: str = ""
    creator_id: str = ""
    reward: str = "0"
    board_id: str | None = None
    parent_task_id: str | None = None
    children: tuple[str, ...] = ()
    group_id: str | None = None


class TaskPage(BaseModel):
    """One page of tasks from the selected provider."""

    tasks: list[TaskView]
    total: int
    has_more: bool


class TaskSubmission(BaseModel):
    """Deliverable body passed through to the provider."""

    body: dict


class TaskReview(BaseModel):
    """Acceptance decision. Does not release funds."""

    approved: bool
    notes: str = ""
    agent_id: str | None = None


class ITaskProvider(ABC):
    """Task engine selected by the registry.

    Implementations save seats and state. They do not lock, release, or
    refund through this interface.
    """

    @abstractmethod
    async def create_task(
        self,
        draft: TaskDraft,
        caller: TaskCaller,
        *,
        idempotency_key: str | None = None,
    ) -> TaskView:
        """Open a task. ``parent_task_id`` empty means a root task."""

    @abstractmethod
    async def get_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        """Read one task."""

    @abstractmethod
    async def list_tasks(
        self,
        caller: TaskCaller,
        *,
        board_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> TaskPage:
        """List tasks. ``board_id`` limits the list to that board."""

    @abstractmethod
    async def join_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        """Take a seat on the task."""

    @abstractmethod
    async def submit_task(
        self,
        task_id: str,
        submission: TaskSubmission,
        caller: TaskCaller,
    ) -> TaskView:
        """Submit the seat's deliverable."""

    @abstractmethod
    async def review_task(
        self,
        task_id: str,
        review: TaskReview,
        caller: TaskCaller,
    ) -> TaskView:
        """Accept or reject a submission."""

    @abstractmethod
    async def cancel_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        """Cancel the task. This method does not refund."""
