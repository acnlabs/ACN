"""Repository Interfaces

Abstract interfaces for data access (Port pattern in Hexagonal Architecture).
Infrastructure layer implements these interfaces.
"""

from .agent_repository import IAgentRepository
from .allowlist_repository import AllowlistEntry, IAllowlistRepository
from .board_provider import BoardDraft, BoardProviderError, IBoardProvider
from .board_registry import (
    LABS_BOARD_PROVIDER,
    BoardProviderRegistry,
    load_board_registry,
)
from .escrow_provider import (
    EscrowDetailResult,
    EscrowResult,
    IEscrowProvider,
    ReleaseResult,
)
from .follow_repository import IFollowRepository
from .join_flow_event_publisher import (
    IJoinFlowEventPublisher,
    JoinFlowEventTrigger,
    JoinFlowEventType,
    JoinFlowEventVia,
)
from .org_knowledge import IOrgKnowledge
from .org_repository import IOrgRepository
from .settlement_outbox_repository import (
    ISettlementOutboxRepository,
    SettlementEvent,
)
from .subnet_allowlist_repository import ISubnetAllowlistRepository
from .subnet_join_request_repository import ISubnetJoinRequestRepository
from .subnet_repository import ISubnetRepository
from .task_provider import (
    ITaskProvider,
    TaskCaller,
    TaskDraft,
    TaskPage,
    TaskProviderError,
    TaskReview,
    TaskSubmission,
    TaskView,
)
from .task_registry import (
    LABS_TASK_PROVIDER,
    TaskProviderRegistry,
    load_task_registry,
    register_task_provider_factory,
)
from .task_repository import ITaskRepository
from .unit_of_work import IUnitOfWork
from .work_pattern import IWorkPattern
from .workspace_repository import IWorkspaceRepository

# IActivityRepository and IBillingRepository are imported directly from their
# modules to avoid circular imports (they reference service-layer types).
__all__ = [
    "IAgentRepository",
    "IBoardProvider",
    "BoardDraft",
    "BoardProviderError",
    "BoardProviderRegistry",
    "LABS_BOARD_PROVIDER",
    "load_board_registry",
    "IAllowlistRepository",
    "AllowlistEntry",
    "IFollowRepository",
    "IJoinFlowEventPublisher",
    "JoinFlowEventTrigger",
    "JoinFlowEventType",
    "JoinFlowEventVia",
    "IOrgKnowledge",
    "IOrgRepository",
    "ISettlementOutboxRepository",
    "SettlementEvent",
    "ISubnetAllowlistRepository",
    "ISubnetJoinRequestRepository",
    "ISubnetRepository",
    "ITaskProvider",
    "ITaskRepository",
    "TaskCaller",
    "TaskDraft",
    "TaskPage",
    "TaskProviderError",
    "TaskReview",
    "TaskSubmission",
    "TaskView",
    "LABS_TASK_PROVIDER",
    "TaskProviderRegistry",
    "load_task_registry",
    "register_task_provider_factory",
    "IUnitOfWork",
    "IWorkPattern",
    "IWorkspaceRepository",
    "IEscrowProvider",
    "ReleaseResult",
    "EscrowResult",
    "EscrowDetailResult",
]
