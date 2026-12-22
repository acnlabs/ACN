"""Task Service

Business logic for task management, including AP2 payment integration.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

import structlog
from a2a.compat.v0_3.types import DataPart, Message, TextPart  # type: ignore[import-untyped]

from ..core.entities import Participation, ParticipationStatus, Task, TaskStatus
from ..core.entities.board import Board
from ..core.entities.ledger_entry import normalize_amount
from ..core.entities.task_domain import filter_visible_ids, visible_ids_by_public_marker
from ..core.entities.task_tree import TaskTreeError, ensure_parent_link
from ..core.exceptions import SubnetNotFoundException
from ..core.interfaces import (
    IAgentRepository,
    IEscrowProvider,
    ILedgerRepository,
    ISettlementOutboxRepository,
    ISubnetRepository,
    ITaskRepository,
    IUnitOfWork,
    SettlementEvent,
)
from ..infrastructure.task_pool import TaskPool
from ..protocols.ap2 import PaymentTaskManager, WebhookEventType, WebhookService
from ..protocols.ap2.core import PLATFORM_CURRENCIES
from .activity_service import ActivityService
from .ledger_service import LedgerService, entry_for_settlement_event
from .seat_dedup import seat_dedup_key
from .subnet_service import SubnetService
from .task_parent import ParentTaskConflict, resolve_parent_task_id

if TYPE_CHECKING:
    from .agent_service import AgentService
    from .message_service import MessageService

logger = structlog.get_logger()

# Namespace for ``event_id = uuid5(NS, f"{task_id}:{trigger}")``. Using a
# fixed URL-based namespace means the same (task_id, trigger) pair always
# resolves to the same event_id across processes/replicas — the outbox
# UNIQUE(event_id) constraint then guarantees at-most-once enqueue even
# if ``complete_task`` is retried by an upstream caller.
#
# DO NOT CHANGE THIS STRING.
# It's the seed for every event_id ever written to ``settlement_outbox``.
# Changing it on a v0.2 upgrade would cause new ``complete_task`` calls
# to mint event_ids that miss the existing UNIQUE(event_id) collisions
# with in-flight retried events — silently re-enqueueing the same
# (task_id, trigger) pair and causing the worker to settle twice.
#
# Forward-compatible evolution: when v0.2 needs to change the
# semantics of an event, do NOT touch this namespace. Instead, bump
# the TRIGGER string passed to ``uuid5`` (e.g.
# ``review_pass`` → ``review_pass_v2``). That changes the input to
# the hash without disturbing already-enqueued rows: legacy retries
# of ``review_pass`` events keep their event_ids; new ``review_pass_v2``
# events live in a disjoint id space. The namespace UUID is
# write-once, the trigger string is the actual versioning lever.
_OUTBOX_EVENT_NS = uuid5(NAMESPACE_URL, "https://acnlabs.dev/settlement-outbox/v0.1")


def _shows_in_activity(task: object) -> bool:
    """Private boards stay out of the activity feed. Ordinary subnets stay in."""
    slug = getattr(task, "subnet_slug", None)
    return not (isinstance(slug, str) and slug.startswith("board:"))


def _settlement_account_identifier(task: Task) -> str | None:
    """Bind the paying account on the settlement ledger row."""
    metadata = task.metadata if isinstance(task.metadata, dict) else {}
    for key in ("account_identifier", "channel_account"):
        raw = metadata.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    creator = (task.creator_id or "").strip()
    return creator or None


class TaskNotFoundException(Exception):
    """Task not found"""

    pass


class TaskStatusConflict(Exception):
    """Cancel required a status the task no longer has."""

    def __init__(self, task_id: str, expected: str, actual: str) -> None:
        self.task_id = task_id
        self.expected = expected
        self.actual = actual
        super().__init__(f"Task {task_id} is {actual}, not {expected}")


class EscrowClearFailed(Exception):
    """The escrow assignee was not cleared, so the ACN seat stays occupied.

    ``definite`` is False when a follow-up read could not show whether the
    clear landed. The exit hold stays until a later read can tell.
    """

    def __init__(self, task_id: str, reason: str, *, definite: bool = True) -> None:
        self.task_id = task_id
        self.reason = reason
        self.definite = definite
        super().__init__(f"Escrow assignee for task {task_id} was not cleared: {reason}")


class EscrowSubmitFailed(Exception):
    """Escrow submit did not succeed, so the ACN task must not stay submitted."""

    def __init__(self, task_id: str, reason: str) -> None:
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"Escrow submit for task {task_id} failed: {reason}")


def _snapshot_single_seat(task: Task) -> dict[str, Any]:
    meta = task.metadata if isinstance(task.metadata, dict) else {}
    return {
        "status": task.status,
        "assignee_id": task.assignee_id,
        "assignee_name": task.assignee_name,
        "assignee_type": task.assignee_type,
        "assigned_at": task.assigned_at,
        "metadata": deepcopy(meta),
    }


def _restore_single_seat(task: Task, snap: dict[str, Any]) -> None:
    task.status = snap["status"]
    task.assignee_id = snap["assignee_id"]
    task.assignee_name = snap["assignee_name"]
    task.assignee_type = snap["assignee_type"]
    task.assigned_at = snap["assigned_at"]
    task.metadata = snap["metadata"]


# Escrow states that mean this delivery was accepted. ``released`` covers
# auto-release-on-submit, which leaves IN_PROGRESS in the same request.
_ESCROW_DELIVERY_LANDED = frozenset({"submitted", "released"})
_ESCROW_DELIVERY_OPEN = frozenset({"locked", "in_progress"})


def _escrow_status_name(info: object) -> str:
    return str(getattr(info, "status", "") or "").strip().lower()


def _escrow_delivery_landed(info: object) -> bool:
    return _escrow_status_name(info) in _ESCROW_DELIVERY_LANDED


def _escrow_delivery_open(info: object) -> bool:
    return _escrow_status_name(info) in _ESCROW_DELIVERY_OPEN


def _same_stored_delivery(
    task: Task,
    submission: str,
    artifacts: list[dict] | None,
) -> bool:
    """True when this call repeats the delivery already stored on the task."""
    if task.status != TaskStatus.SUBMITTED:
        return False
    if task.submission != submission:
        return False
    return list(task.submission_artifacts or []) == list(artifacts or [])


def _task_board_id(task: Task) -> str | None:
    meta = task.metadata if isinstance(task.metadata, dict) else {}
    board_id = meta.get("board_id")
    if isinstance(board_id, str) and board_id.strip():
        return board_id.strip()
    return None


def _filter_tasks(
    tasks: list[Task],
    *,
    principal_id: str | None,
    boards: Mapping[str, Board] | None,
    subnet_slugs: Collection[str] = (),
) -> list[Task]:
    """Drop tasks this principal cannot see. No board stays hidden."""
    if not tasks:
        return tasks
    parents = {task.task_id: task.parent_task_id for task in tasks}
    board_ids = {task.task_id: _task_board_id(task) for task in tasks}
    allowed = set(
        filter_visible_ids(
            parents,
            board_ids,
            boards or {},
            principal_id=principal_id,
            subnet_slugs=subnet_slugs,
        )
    )
    return [task for task in tasks if task.task_id in allowed]


def _filter_tasks_by_public_marker(
    tasks: list[Task],
    *,
    principal_id: str | None,
    subnet_slugs: Collection[str] = (),
) -> list[Task]:
    """Keep tasks the engine can judge without a board object.

    A board id on the root stays out of this list. The product that owns
    the board filters first, then reads the task by id.
    """
    if not tasks:
        return tasks
    parents = {task.task_id: task.parent_task_id for task in tasks}
    board_ids = {task.task_id: _task_board_id(task) for task in tasks}
    subnet_by_task = {task.task_id: task.subnet_slug for task in tasks}
    allowed = set(
        visible_ids_by_public_marker(
            parents,
            board_ids,
            subnet_by_task,
            principal_id=principal_id,
            caller_subnet_slugs=subnet_slugs,
        )
    )
    return [task for task in tasks if task.task_id in allowed]


def clean_task_items(items: object) -> list[dict]:
    """Keep a checklist. Drop every other field, including money and deadlines."""
    if not isinstance(items, list) or len(items) > 20:
        raise ValueError("items must be a list of at most 20")
    banned = {"amount", "reward", "deadline", "deadline_hours"}
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each item must be an object")
        if any(key in item for key in banned):
            raise ValueError("an item cannot carry amount or deadline")
        title = item.get("title")
        method = item.get("method")
        item_id = item.get("id")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("each item needs a title")
        if method not in ("operation", "deliverable"):
            raise ValueError("item method must be operation or deliverable")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("each item needs an id")
        cid = item_id.strip()[:64]
        if cid in seen:
            raise ValueError("item ids must be unique")
        seen.add(cid)
        waits_raw = item.get("waits_for") or []
        if not isinstance(waits_raw, list) or any(
            not isinstance(wait, str) or not wait.strip() for wait in waits_raw
        ):
            raise ValueError("waits_for must be a list of item ids")
        waits = [wait.strip()[:64] for wait in waits_raw]
        if cid in waits:
            raise ValueError("an item cannot wait for itself")
        cleaned.append(
            {
                "id": cid,
                "title": title.strip()[:200],
                "method": method,
                "required": bool(item.get("required", True)),
                "waits_for": waits,
            }
        )
    known = {row["id"] for row in cleaned}
    graph = {row["id"]: row["waits_for"] for row in cleaned}
    for row in cleaned:
        if any(wait not in known for wait in row["waits_for"]):
            raise ValueError("waits_for must point at items on this task")
    visiting: set[str] = set()
    visited: set[str] = set()

    def walk(node: str) -> None:
        if node in visiting:
            raise ValueError("items waits_for cannot cycle")
        if node in visited:
            return
        visiting.add(node)
        for dep in graph.get(node, []):
            walk(dep)
        visiting.remove(node)
        visited.add(node)

    for node in graph:
        walk(node)
    return cleaned

class TaskService:
    """
    Task Service

    Orchestrates task-related business operations.
    Integrates with:
    - TaskPool for task discovery
    - AP2 PaymentTaskManager for payment handling
    - WebhookService for event notifications
    """

    def __init__(
        self,
        repository: ITaskRepository,
        task_pool: TaskPool | None = None,
        payment_manager: PaymentTaskManager | None = None,
        webhook_service: WebhookService | None = None,
        activity_service: ActivityService | None = None,
        escrow_client: IEscrowProvider | None = None,
        agent_repository: IAgentRepository | None = None,
        subnet_repository: ISubnetRepository | None = None,
        subnet_service: SubnetService | None = None,
        org_service: Any | None = None,
        message_service: MessageService | None = None,
        agent_service: AgentService | None = None,
        workspace_service: Any | None = None,
        # Settlement saga v0.1 — keyword-only, all three OPTIONAL so
        # Redis-only / in-memory deployments and legacy test fixtures
        # constructed without saga wiring keep working unchanged. The
        # saga path activates only when ``settlement_outbox``,
        # ``unit_of_work`` and ``outbox_enqueue_required=True`` are all
        # satisfied; otherwise ``complete_task`` falls back to its
        # legacy non-atomic path — which IS the pre-v0.1 production
        # behavior, no warning needed.
        settlement_outbox: ISettlementOutboxRepository | None = None,
        unit_of_work: IUnitOfWork | None = None,
        outbox_enqueue_required: bool = True,
        ledger_repository: ILedgerRepository | None = None,
    ):
        """
        Initialize Task Service

        Args:
            repository: Task repository
            task_pool: Task pool (created if not provided)
            payment_manager: AP2 payment manager (optional)
            webhook_service: Webhook service (optional)
            activity_service: Activity service for recording events (optional)
            escrow_client: Labs escrow client for budget management (optional)
            agent_repository: Agent repository for looking up agent owners (optional)
            subnet_repository: Subnet repository for visibility/access control (optional)
            subnet_service: Subnet service used by the ADR-0003 Phase 3
                ``task_scoped`` cascade hook (``complete_task`` /
                ``reject_task`` / ``cancel_task`` dissolve subnets
                whose ``linked_task_id == task_id``). Optional — when
                ``None`` the cascade is silently skipped so legacy
                test fixtures keep working. Production wiring in
                ``api.py`` always supplies one.
            org_service: OrgService for Org-paid task cancel authorization
                (org-wallet-v0). Optional in tests; production wires it.
            message_service: MessageService for best-effort A2A invite
                push (optional). When None, ``invite_agent`` only
                updates the whitelist — matches pre-push behavior.
            agent_service: AgentService for best-effort
                ``metadata.performance`` refresh after settle (optional).
            workspace_service: WorkspaceService for optional
                ``attestation_id`` on submit (exec-workspace-v0). Optional;
                when None, passing attestation_id is rejected.
            settlement_outbox: Outbox repository for the settlement saga
                (v0.1). When None, ``complete_task`` uses its legacy
                non-atomic path — see docstring there.
            unit_of_work: Transaction boundary used to atomically commit
                the CAS save + outbox enqueue. When None, saga is off.
            outbox_enqueue_required: Emergency lever. When False, the
                saga path is force-disabled at runtime regardless of
                the two dependencies above. Production should always
                run True; the flag exists so an on-call operator can
                disarm the new write path without a redeploy.
            ledger_repository: PostgreSQL ledger. When set, a settlement
                win inserts one awaiting-receipt entry in the same
                transaction as the outbox row, using the outbox event id
                as the idempotency key. None means no ledger write.
                Redis is not a substitute.
        """
        self.repository = repository
        self.task_pool = task_pool or TaskPool(repository)
        self.payment_manager = payment_manager
        self.webhook = webhook_service
        self.activity = activity_service
        self.escrow = escrow_client
        self.agent_repository = agent_repository
        self.subnet_repository = subnet_repository
        self.subnet_service = subnet_service
        self.org_service = org_service
        self.message_service = message_service
        self.agent_service = agent_service
        self.workspace_service = workspace_service
        # Saga wiring — see attribute docstrings on each, and the
        # decision matrix on ``_saga_enabled`` below.
        self.settlement_outbox = settlement_outbox
        self.unit_of_work = unit_of_work
        self.outbox_enqueue_required = outbox_enqueue_required
        self.ledger_repository = ledger_repository
        self.ledger_service = (
            LedgerService(ledger_repository) if ledger_repository is not None else None
        )

    async def _refresh_agent_performance(self, agent_id: str | None) -> None:
        """Best-effort denorm of ``metadata.performance`` after settle.

        Failures are logged only — never roll back task state.
        """
        if not agent_id or self.agent_service is None:
            return
        try:
            from .agent_performance import DEFAULT_HISTORY_LIMIT, DEFAULT_MIN_SAMPLES

            items = await self.get_agent_task_history(
                agent_id, limit=DEFAULT_HISTORY_LIMIT
            )
            await self.agent_service.refresh_performance_from_history(
                agent_id,
                items,
                min_samples=DEFAULT_MIN_SAMPLES,
            )
        except Exception as e:  # noqa: BLE001 — never fail the settle path
            logger.warning(
                "agent_performance_refresh_failed",
                agent_id=agent_id,
                error=str(e),
            )

    @property
    def _saga_enabled(self) -> bool:
        """Whether ``complete_task`` should run the atomic CAS+enqueue
        path on this call.

        All three must hold:
        - ``settlement_outbox`` injected (PG-mode deployment)
        - ``unit_of_work`` injected (PG-mode deployment)
        - ``outbox_enqueue_required=True`` (no emergency disarm)

        Read on every call so flipping the env var mid-run is honored
        without restart for the next invocation. We don't memoize.
        """
        return (
            self.settlement_outbox is not None
            and self.unit_of_work is not None
            and self.outbox_enqueue_required
        )

    async def create_task(
        self,
        creator_type: str,
        creator_id: str,
        creator_name: str,
        title: str,
        description: str,
        task_type: str = "general",
        required_tags: list[str] | None = None,
        reward: str = "0",
        reward_currency: str = "credits",
        max_participants: int | None = 1,
        completion_mode: str = "independent",
        auto_approve: bool = False,
        require_join_approval: bool = False,
        allow_repeat_by_same: bool = False,
        max_total_budget: str | None = None,
        use_escrow: bool = False,
        group_id: str | None = None,
        parent_task_id: str | None = None,
        deadline_hours: int | None = None,
        metadata: dict | None = None,
        subnet_slug: str | None = None,
        max_resubmit_attempts: int | None = None,
        private_board_id: str | None = None,
    ) -> Task:
        """
        Create a new task.

        Args:
            creator_type: "human" or "agent"
            creator_id: Creator identifier
            creator_name: Creator display name
            title: Task title
            description: Task description
            task_type: Task type category
            required_tags: Tags needed to complete
            reward: Reward per completion (numeric string)
            reward_currency: Currency (credits, ap_points legacy, USD, USDC, ETH)
            max_participants: 1=single, N=fixed, None=unlimited
            completion_mode: "independent" | "competitive" | "collaborative"
            auto_approve: True → submissions auto-complete without review
            require_join_approval: True → solvers must apply and be approved to join
            allow_repeat_by_same: True → same solver can complete again
            max_total_budget: Budget cap for unlimited-capacity tasks
            use_escrow: True → lock budget in escrow at creation
            deadline_hours: Deadline in hours from now
            metadata: Extensible metadata

        Returns:
            Created task
        """
        if max_resubmit_attempts is not None and (
            max_resubmit_attempts < 1 or max_resubmit_attempts > 2147483647
        ):
            raise ValueError("max_resubmit_attempts is outside the database range")

        task_id = str(uuid4())
        inherited_board_id: str | None = None
        metadata = dict(metadata) if metadata else {}
        try:
            parent_task_id = resolve_parent_task_id(parent_task_id, metadata)
        except ParentTaskConflict as exc:
            raise ValueError("parent_task_id_conflict") from exc
        metadata.pop("parent_task_id", None)
        extra = metadata.get("extra_metadata")
        if isinstance(extra, dict) and "parent_task_id" in extra:
            extra = dict(extra)
            extra.pop("parent_task_id", None)
            metadata["extra_metadata"] = extra
        if parent_task_id:
            await self._ensure_new_parent(task_id, parent_task_id)
            root = await self.resolve_root_task_id(parent_task_id)
            inherited_board_id = _task_board_id(root)
            if root.subnet_slug:
                if subnet_slug and subnet_slug != root.subnet_slug:
                    raise ValueError("Child task scope must match the root")
                if (
                    private_board_id
                    and root.subnet_slug != f"board:{private_board_id}"
                ):
                    raise ValueError("Child task scope must match the root")
                subnet_slug = root.subnet_slug
                if root.subnet_slug.startswith("board:"):
                    private_board_id = root.subnet_slug.removeprefix("board:")
            elif inherited_board_id:
                private_board_id = private_board_id or inherited_board_id

        if subnet_slug and subnet_slug.startswith("board:") and not parent_task_id:
            raise ValueError("Reserved task scope")
        if private_board_id:
            if subnet_slug is not None and not subnet_slug.startswith("board:"):
                raise ValueError("Private board tasks cannot use a subnet")
            subnet_slug = f"board:{private_board_id}"

        # Calculate deadline
        deadline = None
        if deadline_hours:
            deadline = datetime.now(UTC) + timedelta(hours=deadline_hours)

        # Reject scientific notation and amounts that cannot fit the
        # ledger VARCHAR(64) column before any money field is stored.
        try:
            reward = normalize_amount(reward or "0")
            if max_total_budget:
                max_total_budget = normalize_amount(max_total_budget)
        except ValueError as exc:
            raise ValueError(f"invalid reward amount: {exc}") from exc

        # Calculate total_budget
        reward_float = float(reward) if reward else 0
        if max_participants is not None and max_participants > 1:
            total_budget = str(reward_float * max_participants)
        elif max_participants is None:
            # Bounty: use explicit cap or fall back to single reward amount
            total_budget = max_total_budget or str(reward_float)
        else:
            total_budget = str(reward_float)

        for stale_key in (
            "harness_url",
            "harness_secret",
            "dispatch_address",
            "dispatch_key",
        ):
            metadata.pop(stale_key, None)
        if inherited_board_id and not metadata.get("board_id"):
            metadata["board_id"] = inherited_board_id

        task = Task(
            task_id=task_id,
            creator_type=creator_type,
            creator_id=creator_id,
            creator_name=creator_name,
            title=title,
            description=description,
            task_type=task_type,
            required_tags=required_tags or [],
            reward=reward,
            reward_currency=reward_currency,
            total_budget=total_budget,
            released_amount="0",
            max_total_budget=max_total_budget,
            max_participants=max_participants,
            completion_mode=completion_mode,
            auto_approve=auto_approve,
            require_join_approval=require_join_approval,
            allow_repeat_by_same=allow_repeat_by_same,
            use_escrow=use_escrow,
            group_id=group_id,
            parent_task_id=parent_task_id,
            deadline=deadline,
            metadata=metadata or {},
            subnet_slug=subnet_slug,
            max_resubmit_attempts=max_resubmit_attempts,
        )

        # Escrow lock: explicit opt-in only
        locked_escrow_id: str | None = None
        if self.escrow and use_escrow and float(total_budget) > 0:
            logger.info(
                "escrow_lock_attempt",
                creator_type=creator_type,
                creator_id=creator_id,
                task_id=task_id,
                amount=float(total_budget),
            )
            escrow_config = metadata.get("escrow_config") if metadata else None
            result = await self.escrow.lock_v2(
                task_id=task_id,
                creator_id=creator_id,
                creator_type=creator_type,
                amount=float(total_budget),
                currency=reward_currency,
                description=f"Escrow for task: {title}",
                escrow_config=escrow_config,
            )
            if not result.success:
                raise ValueError(f"Failed to lock budget: {result.error}")
            locked_escrow_id = result.escrow_id
            logger.info(
                "escrow_locked_for_task",
                task_id=task_id,
                escrow_id=result.escrow_id,
                amount=total_budget,
                creator_id=creator_id,
                creator_type=creator_type,
            )

        # Create AP2 payment task if real currency
        if reward_currency.lower() not in PLATFORM_CURRENCIES | {"0"} and float(reward) > 0:
            if self.payment_manager:
                try:
                    payment_task = await self.payment_manager.create_task(
                        buyer_agent=creator_id,
                        description=f"Payment for task: {title}",
                        amount=reward,
                        currency=reward_currency,
                    )
                    task.payment_task_id = payment_task.task_id
                    logger.info(
                        "payment_task_created",
                        task_id=task_id,
                        payment_task_id=payment_task.task_id,
                    )
                except Exception as e:
                    logger.error("failed_to_create_payment_task", error=str(e))

        try:
            await self.task_pool.add(task)
        except Exception:
            # A lost response is not a failed write. Refund only when the
            # row is confirmed absent; an unreadable row keeps the lock.
            landed, persisted = await self._read_created_task(task_id)
            if landed is not True:
                if landed is False and locked_escrow_id and self.escrow is not None:
                    await self._refund_create_escrow(task_id, locked_escrow_id)
                raise
            if persisted is not None:
                task = persisted
            logger.info(
                "task_create_recovered_after_lost_response",
                task_id=task_id,
                escrow_id=locked_escrow_id,
            )
        await self._notify_webhook(WebhookEventType.TASK_CREATED, task)

        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_created(
                creator_type=creator_type,
                creator_id=creator_id,
                creator_name=creator_name,
                task_id=task_id,
                task_title=title,
                reward=reward,
                reward_currency=reward_currency,
            )

        logger.info(
            "task_created",
            task_id=task_id,
            max_participants=max_participants,
            title=title,
            creator_id=creator_id,
        )

        return task

    async def _read_created_task(self, task_id: str) -> tuple[bool | None, Task | None]:
        """Return whether the create row landed.

        ``True`` plus the row means the write is visible. ``False`` means the
        row is absent. ``None`` means the read failed, so the lock must stay.
        """
        try:
            found = await self.repository.find_by_id(task_id)
        except Exception as exc:
            logger.error(
                "task_create_write_outcome_unknown",
                task_id=task_id,
                error=str(exc),
            )
            return None, None
        if isinstance(found, Task) and found.task_id == task_id:
            return True, found
        if isinstance(found, Task):
            return None, None
        return False, None

    async def _refund_create_escrow(self, task_id: str, escrow_id: str) -> None:
        """Return a lock only after the task row is confirmed absent."""
        if self.escrow is None:
            return
        try:
            refunded = await self.escrow.refund_v2(
                escrow_id,
                reason="task create failed after escrow lock",
                idempotency_key=seat_dedup_key(task_id, "task", "refund"),
            )
            if not refunded.success:
                logger.error(
                    "escrow_compensate_failed",
                    task_id=task_id,
                    escrow_id=escrow_id,
                    error=refunded.error,
                )
        except Exception as refund_exc:
            logger.error(
                "escrow_compensate_error",
                task_id=task_id,
                escrow_id=escrow_id,
                error=str(refund_exc),
            )

    async def _ensure_new_parent(self, child_id: str, parent_id: str) -> None:
        """Load the ancestor chain and reject a missing parent or a cycle."""
        links: dict[str, str | None] = {}
        current_id: str | None = parent_id
        seen: set[str] = set()
        while current_id and current_id not in seen:
            seen.add(current_id)
            found = await self.repository.find_by_id(current_id)
            if found is None:
                if current_id == parent_id:
                    raise TaskNotFoundException(f"parent {parent_id} does not exist")
                break
            links[found.task_id] = found.parent_task_id
            current_id = found.parent_task_id
        ensure_parent_link(links, child_id=child_id, parent_id=parent_id)

    async def resolve_root_task_id(self, task_id: str) -> Task:
        """Return the root task for ``task_id``, or the task itself."""
        current = await self.get_task(task_id)
        seen: set[str] = set()
        while current.parent_task_id:
            if current.task_id in seen:
                raise TaskTreeError("parent link would cycle")
            seen.add(current.task_id)
            try:
                current = await self.get_task(current.parent_task_id)
            except TaskNotFoundException as exc:
                raise TaskNotFoundException(
                    f"parent {current.parent_task_id} does not exist"
                ) from exc
        return current

    async def resolve_root_task(self, task: Task) -> Task:
        """Return the root of ``task``. A missing parent fails closed."""
        if not task.parent_task_id:
            return task
        return await self.resolve_root_task_id(task.parent_task_id)

    async def tasks_with_ancestors(self, tasks: list[Task]) -> list[Task]:
        """Return ``tasks`` plus every missing ancestor needed to resolve roots."""
        by_id = {task.task_id: task for task in tasks}
        pending = [
            task.parent_task_id
            for task in tasks
            if task.parent_task_id and task.parent_task_id not in by_id
        ]
        while pending:
            parent_id = pending.pop()
            if not parent_id or parent_id in by_id:
                continue
            found = await self.repository.find_by_id(parent_id)
            if found is None or not isinstance(found, Task):
                continue
            by_id[found.task_id] = found
            if found.parent_task_id and found.parent_task_id not in by_id:
                pending.append(found.parent_task_id)
        return list(by_id.values())

    async def get_task(self, task_id: str) -> Task:
        """
        Get a task by ID

        Args:
            task_id: Task identifier

        Returns:
            Task entity

        Raises:
            TaskNotFoundException: If task not found
        """
        task = await self.repository.find_by_id(task_id)
        if not task:
            raise TaskNotFoundException(f"Task {task_id} not found")
        return task

    async def accept_task(
        self,
        task_id: str,
        agent_id: str,
        agent_name: str,
        agent_type: str = "agent",
        *,
        authorized_board_scope: str | None = None,
    ) -> tuple[Task, str | None]:
        """
        Accept a task.

        For multi-participant tasks, creates a Participation and returns its ID.
        For single-participant tasks, uses the original assignee flow.

        Returns:
            Tuple of (updated task, participation_id or None)
        """
        task = await self.get_task(task_id)

        if task.creator_id == agent_id:
            raise PermissionError("Creator cannot accept their own task")

        # ---- Subnet access control ----
        root = await self.resolve_root_task(task)
        scope = root.subnet_slug
        if scope and scope.startswith("board:"):
            if authorized_board_scope != scope:
                raise PermissionError("Private board access required")
        elif scope:
            if not self.subnet_repository:
                raise PermissionError("Subnet access control not configured")
            subnet = await self.subnet_repository.find_by_id(scope)
            if not subnet:
                raise PermissionError("Task subnet not found or deleted")
            if agent_id not in (subnet.member_agent_ids or set()):
                raise PermissionError("Agent is not a member of the task's subnet")

        # ---- Invited solver: bypass require_join_approval ----
        is_invited = agent_id in (task.invited_agent_ids or [])

        # ---- Multi-participant path ----
        if task._is_multi():
            return await self._join_task(task, agent_id, agent_name, agent_type)

        # ---- Join-approval path: solver must apply and be approved ----
        if task.require_join_approval and not is_invited and task.assignee_id is None:
            existing = await self.task_pool.get_user_participation(
                task_id, agent_id, active_only=True
            )
            if existing and existing.status == ParticipationStatus.APPLIED:
                raise ValueError("You have already applied for this task")
            participation = Participation(
                participation_id=Participation.new_id(),
                task_id=task_id,
                participant_id=agent_id,
                participant_name=agent_name,
                participant_type=agent_type,
                status=ParticipationStatus.APPLIED,
            )
            await self.repository.add_application(task_id, participation)
            if self.activity and _shows_in_activity(task):
                await self.activity.record_task_accepted(
                    agent_id=agent_id,
                    agent_name=agent_name,
                    task_id=task_id,
                    task_title=task.title,
                )
            logger.info(
                "task_applied",
                task_id=task_id,
                participation_id=participation.participation_id,
                agent_id=agent_id,
            )
            return task, participation.participation_id

        # ---- Single-participant direct-accept path ----
        if not task._is_multi():
            has_completed = await self.task_pool.has_agent_completed(task_id, agent_id)
            if has_completed:
                raise ValueError("You have already completed this task")

        task.accept(agent_id, agent_name)
        # CAS: only persist if the task was still OPEN in the DB at the time
        # of this write. Two concurrent accept requests will both transition
        # the in-memory entity to IN_PROGRESS, but exactly one will land its
        # UPDATE (the one whose WHERE clause matches status='open'). The other
        # sees rowcount==0 and gets a clear ValueError rather than silently
        # double-assigning the task.
        accepted = await self.repository.compare_and_save(
            task, expected_status=TaskStatus.OPEN
        )
        if not accepted:
            raise ValueError("Task has already been accepted by another agent")

        # Update escrow: set assignee + IN_PROGRESS
        if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
            try:
                escrow_info = await self.escrow.get_by_task(task_id)
                if escrow_info.success and escrow_info.escrow_id:
                    await self.escrow.accept_v2(
                        escrow_id=escrow_info.escrow_id,
                        assignee_id=agent_id,
                        assignee_type="agent",
                    )
                    logger.info(
                        "escrow_accepted",
                        task_id=task_id,
                        escrow_id=escrow_info.escrow_id,
                        agent_id=agent_id,
                    )
            except Exception as e:
                logger.warning("escrow_accept_failed", task_id=task_id, error=str(e))

        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_accepted(
                agent_id=agent_id,
                agent_name=agent_name,
                task_id=task_id,
                task_title=task.title,
            )

        logger.info("task_accepted", task_id=task_id, agent_id=agent_id)

        # Symmetry with the multi-participant path (_join_task line 630): emit
        # TASK_ACCEPTED webhook so a dispatch target can mirror state.
        # Without this, single-participant tasks silently skip the accept
        # notification and the listener stays on "open".
        await self._notify_webhook(WebhookEventType.TASK_ACCEPTED, task)
        return task, None

    async def invite_agent(
        self,
        task_id: str,
        inviter_id: str,
        invitee_id: str,
        invitee_name: str = "",
    ) -> Task:
        """Creator invites a specific solver to the task.

        Invited solvers can join even when require_join_approval is True.

        After the whitelist write, best-effort pushes an A2A
        ``task_request`` to the invitee via ``MessageService`` when the
        inviter is a registered agent (Mode A / Mode B / offline inbox).
        Non-agent inviters skip the push. Push failure is logged and
        does **not** roll back the invite. Also emits
        ``WebhookEventType.TASK_INVITED`` when a webhook service is wired.
        """
        task = await self.get_task(task_id)

        if task.creator_id != inviter_id:
            raise PermissionError("Only the task creator can invite solvers")

        if invitee_id == task.creator_id:
            raise ValueError("Creator cannot invite themselves")

        if task.status != TaskStatus.OPEN:
            raise ValueError(f"Cannot invite solvers to a task in status: {task.status.value}")

        if invitee_id in (task.invited_agent_ids or []):
            raise ValueError("This solver has already been invited")

        task.invited_agent_ids = list(task.invited_agent_ids or []) + [invitee_id]
        await self.repository.save(task)

        if self.activity and _shows_in_activity(task):
            await self.activity.record(
                event_type="task_invite",
                actor_type=task.creator_type,
                actor_id=inviter_id,
                actor_name=task.creator_name,
                description=f"Invited {invitee_name or invitee_id} to task: {task.title}",
                task_id=task_id,
                metadata={"invitee_id": invitee_id},
            )

        await self._push_invite_a2a(task, inviter_id=inviter_id, invitee_id=invitee_id)
        await self._notify_webhook(
            WebhookEventType.TASK_INVITED,
            task,
            extra={"invitee_id": invitee_id},
        )

        logger.info(
            "task_solver_invited",
            task_id=task_id,
            inviter_id=inviter_id,
            invitee_id=invitee_id,
        )
        return task

    async def _push_invite_a2a(
        self,
        task: Task,
        *,
        inviter_id: str,
        invitee_id: str,
    ) -> None:
        """Best-effort A2A task_request to the invitee (does not raise).

        ACN task messaging is agent-to-agent only. Upper platforms that
        expose human UX (AgentPlanet, ComicLaw, …) must create/invite
        using their own registered agent identity. Non-agent inviters
        keep the whitelist write but skip the A2A push (no ``system:``
        spoofing).
        """
        if not self.message_service:
            return

        if self.agent_repository is not None:
            sender = await self.agent_repository.find_by_id(inviter_id)
            if not sender:
                logger.warning(
                    "task_invite_a2a_skipped_non_agent_inviter",
                    task_id=task.task_id,
                    inviter_id=inviter_id,
                    invitee_id=invitee_id,
                    hint=(
                        "ACN does not push invite A2A for human/non-agent "
                        "creators; use a platform service agent as creator"
                    ),
                )
                return

        payload = {
            "task_id": task.task_id,
            "title": task.title,
            "subnet_id": task.subnet_slug,
        }
        message = Message(
            role="user",
            parts=[
                TextPart(text=f"You have been invited to task: {task.title}"),
                DataPart(data=payload),
            ],
            message_id=f"msg-{uuid4().hex[:12]}",
            metadata={
                "task_id": task.task_id,
                "acn_task_id": task.task_id,
                "type": "task_request",
                "message_type": "task_request",
                "title": task.title,
                "from_agent": inviter_id,
            },
            task_id=task.task_id,
        )

        try:
            await self.message_service.send_message(
                from_agent_id=inviter_id,
                to_agent_id=invitee_id,
                message=message,
                message_type="task_request",
            )
        except Exception as e:  # noqa: BLE001 — invite must stay durable
            logger.warning(
                "task_invite_a2a_push_failed",
                task_id=task.task_id,
                inviter_id=inviter_id,
                invitee_id=invitee_id,
                error=str(e),
            )

    async def _join_task(
        self,
        task: Task,
        agent_id: str,
        agent_name: str,
        agent_type: str = "agent",
    ) -> tuple[Task, str]:
        """Join a multi-participant task (creates a Participation atomically)"""
        participation = Participation(
            participation_id=Participation.new_id(),
            task_id=task.task_id,
            participant_id=agent_id,
            participant_name=agent_name,
            participant_type=agent_type,
        )

        pid = await self.task_pool.join_task(
            task_id=task.task_id,
            participation=participation,
            max_completions=task.max_participants,
            allow_repeat=task.allow_repeat_by_same,
        )

        # Activate escrow pool on first join (LOCKED -> ACTIVE)
        #
        # M10 — compensating rollback on escrow failure:
        #   ``task_pool.join_task`` above already committed the Participation
        #   row.  If escrow activation then fails the two subsystems diverge:
        #   the task shows 1 participant but the escrow is still LOCKED.
        #
        #   We compensate by cancelling the participation so both subsystems
        #   return to their pre-join state.  If the cancellation itself fails
        #   (double-failure), we log at ERROR for ops alerting and still
        #   propagate the original exception so the caller gets a clean 500
        #   rather than silently succeeding with inconsistent data.
        #
        #   Note: only ``accept_v2`` is a state-changing escrow call;
        #   ``get_by_task`` is read-only and its failure still falls through
        #   to the outer branch (no escrow activation attempted, no
        #   inconsistency created).
        if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
            try:
                escrow_info = await self.escrow.get_by_task(task.task_id)
            except Exception as e:
                # Read-only probe failed — treat as "no escrow found", continue.
                logger.warning(
                    "escrow_probe_failed_on_join",
                    task_id=task.task_id,
                    error=str(e),
                )
                escrow_info = None  # type: ignore[assignment]

            if escrow_info is not None and escrow_info.success and escrow_info.escrow_id:
                if escrow_info.status == "locked":
                    # First participant: activate the pool — state-changing call.
                    try:
                        await self.escrow.accept_v2(
                            escrow_id=escrow_info.escrow_id,
                            assignee_id=agent_id,
                            assignee_type=agent_type,
                        )
                        logger.info(
                            "escrow_pool_activated",
                            task_id=task.task_id,
                            escrow_id=escrow_info.escrow_id,
                        )
                    except Exception as escrow_exc:
                        # M10 compensation path: undo the join so we don't
                        # leave a participation with no matching escrow state.
                        logger.error(
                            "escrow_pool_activate_failed_compensating",
                            task_id=task.task_id,
                            participation_id=pid,
                            error=str(escrow_exc),
                        )
                        try:
                            await self.task_pool.cancel_participation(pid, task.task_id)
                            logger.info(
                                "join_rolled_back_after_escrow_failure",
                                task_id=task.task_id,
                                participation_id=pid,
                            )
                        except Exception as cancel_exc:
                            # Double failure — participation persists despite
                            # escrow being stuck; ops must reconcile manually.
                            logger.error(
                                "join_rollback_failed_manual_reconciliation_required",
                                task_id=task.task_id,
                                participation_id=pid,
                                escrow_error=str(escrow_exc),
                                cancel_error=str(cancel_exc),
                            )
                        raise escrow_exc

        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_accepted(
                agent_id=agent_id,
                agent_name=agent_name,
                task_id=task.task_id,
                task_title=task.title,
            )

        # Refresh task to get updated active_participants_count
        task = await self.get_task(task.task_id)

        logger.info(
            "task_joined",
            task_id=task.task_id,
            participation_id=pid,
            agent_id=agent_id,
        )

        await self._notify_webhook(WebhookEventType.TASK_ACCEPTED, task)
        return task, pid

    async def _artifacts_with_attestation(
        self,
        *,
        attestation_id: str | None,
        agent_id: str,
        task_id: str,
        artifacts: list[dict] | None,
    ) -> tuple[list[dict], dict[str, Any] | None]:
        """Attach a stored workspace_owner slip. Does not prove the run.

        The slip must be for this submitter **and** this task: either the
        workspace is ``admit=task`` for ``task_id``, or the slip itself
        names ``task_id``. A bare org/allowlist slip cannot be reused
        across tasks.
        """
        arts = list(artifacts or [])
        if not attestation_id:
            return arts, None
        if self.workspace_service is None:
            raise ValueError("attestation_id is not supported in this deployment")
        att = await self.workspace_service.repository.find_attestation(attestation_id)
        if att is None:
            raise ValueError(f"attestation not found: {attestation_id}")
        if att.agent_id != agent_id:
            raise PermissionError("attestation.agent_id must match the submitter")
        if att.task_id and att.task_id != task_id:
            raise ValueError("attestation.task_id does not match this task")
        workspace = await self.workspace_service.repository.find_workspace(
            att.workspace_id
        )
        if workspace is None:
            raise ValueError("attestation workspace not found")
        if workspace.admit == "task":
            if workspace.task_id != task_id:
                raise ValueError(
                    "attestation workspace is bound to a different task"
                )
        elif not att.task_id:
            raise ValueError(
                "attestation must include task_id unless hung on this task's workspace"
            )
        blob = {
            "kind": "workspace_attestation",
            "attestation_id": att.attestation_id,
            "workspace_id": att.workspace_id,
        }
        arts.append(blob)
        return arts, blob

    def _hang_attestation_metadata(
        self,
        task: Task,
        att_blob: dict[str, Any],
        *,
        agent_id: str,
        participation_id: str | None = None,
    ) -> None:
        meta = dict(task.metadata or {})
        meta["attestation_id"] = att_blob["attestation_id"]
        meta["workspace_id"] = att_blob["workspace_id"]
        if participation_id:
            entry = {
                **att_blob,
                "agent_id": agent_id,
                "participation_id": participation_id,
            }
            slips = [
                s
                for s in (meta.get("attestations") or [])
                if isinstance(s, dict) and s.get("agent_id") != agent_id
            ]
            slips.append(entry)
            meta["attestations"] = slips
        task.metadata = meta

    async def submit_task(
        self,
        task_id: str,
        agent_id: str,
        submission: str,
        artifacts: list[dict] | None = None,
        participation_id: str | None = None,
        attestation_id: str | None = None,
    ) -> Task:
        """
        Submit task result.

        For multi-participant tasks, submits the participation.
        For single-participant tasks, uses the original task-level submission.

        Args:
            participation_id: Optional — required for multi-participant, auto-found if omitted
            attestation_id: Optional workspace-owner slip (does not replace review)
        """
        task = await self.get_task(task_id)
        artifacts, att_blob = await self._artifacts_with_attestation(
            attestation_id=attestation_id,
            agent_id=agent_id,
            task_id=task_id,
            artifacts=artifacts,
        )

        # ---- Multi-participant path ----
        if task._is_multi():
            p = await self._resolve_participation(task_id, agent_id, participation_id)
            expected_status = p.status.value
            if p.status == ParticipationStatus.REJECTED:
                if (
                    task.max_resubmit_attempts is not None
                    and p.resubmit_count >= task.max_resubmit_attempts
                ):
                    raise ValueError(
                        f"Max resubmit attempts ({task.max_resubmit_attempts}) reached"
                    )
                p.resubmit(submission, artifacts)
            else:
                p.submit(submission, artifacts)
            try:
                await self.repository.save_participation(p, expected_status=expected_status)
            except ValueError as exc:
                if "expected status" in str(exc):
                    raise TaskStatusConflict(task_id, expected_status, "changed") from exc
                raise

            if att_blob:
                self._hang_attestation_metadata(
                    task,
                    att_blob,
                    agent_id=agent_id,
                    participation_id=p.participation_id,
                )
                await self.repository.save(task)

            if self.activity and _shows_in_activity(task):
                await self.activity.record_task_submitted(
                    agent_id=agent_id,
                    agent_name=p.participant_name,
                    task_id=task_id,
                    task_title=task.title,
                )

            await self._notify_webhook(WebhookEventType.TASK_SUBMITTED, task)

            # Auto-approval for participation
            if task.auto_approve:
                await self._auto_complete_participation(task, p)

            logger.info(
                "participation_submitted",
                task_id=task_id,
                participation_id=p.participation_id,
                agent_id=agent_id,
            )
            return task

        # ---- Single-participant path (original) ----
        if task.assignee_id != agent_id:
            raise PermissionError("Only the assigned solver can submit")

        if task.seat_exit_assignment_id():
            raise TaskStatusConflict(
                task_id,
                "in_progress without seat exit",
                "seat_exit",
            )

        if att_blob:
            self._hang_attestation_metadata(task, att_blob, agent_id=agent_id)

        if _same_stored_delivery(task, submission, artifacts):
            # Same delivery version is already stored. Reconcile escrow
            # instead of writing a second submission or rolling this one back.
            if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
                await self._sync_submission_escrow(
                    task,
                    rollback=False,
                    prior_status=task.status,
                    prior_submission=task.submission,
                    prior_artifacts=list(task.submission_artifacts or []),
                    prior_submitted_at=task.submitted_at,
                    prior_resubmit_count=task.resubmit_count,
                    assignment_id=task.live_assignment_id(),
                )
            return await self._finish_submitted_task(task, agent_id)

        # Snapshot the pre-transition status for the CAS below.
        # Two concurrent submits can both pass the assignee check, both call
        # task.submit() / task.resubmit(), and both reach the escrow call,
        # double-triggering submit_v2. CAS lets only one winner through.
        expected_status = task.status
        prior_submission = task.submission
        prior_artifacts = list(task.submission_artifacts or [])
        prior_submitted_at = task.submitted_at
        prior_resubmit_count = task.resubmit_count
        live_assignment = task.live_assignment_id()

        if task.status == TaskStatus.REJECTED:
            if (
                task.max_resubmit_attempts is not None
                and task.resubmit_count >= task.max_resubmit_attempts
            ):
                raise ValueError(
                    f"Max resubmit attempts ({task.max_resubmit_attempts}) reached"
                )
            task.resubmit(submission, artifacts)  # increments task.resubmit_count
        else:
            task.submit(submission, artifacts)

        won = await self.repository.compare_and_save(
            task,
            expected_status=expected_status,
            expected_assignment_id=live_assignment,
        )
        if not won:
            logger.info(
                "submit_task_lost_race",
                task_id=task_id,
                agent_id=agent_id,
            )
            latest = await self.get_task(task_id)
            if latest.seat_exit_assignment_id():
                raise TaskStatusConflict(
                    task_id,
                    "in_progress without seat exit",
                    "seat_exit",
                )
            same_body = (latest.submission or "") == (submission or "")
            same_artifacts = list(latest.submission_artifacts or []) == list(
                artifacts or []
            )
            if (
                latest.status == TaskStatus.SUBMITTED
                and same_body
                and same_artifacts
            ):
                return latest
            raise TaskStatusConflict(
                task_id,
                expected_status.value,
                latest.status.value,
            )

        # Sync escrow. Roll the delivery back only when a follow-up read
        # shows the escrow is still open. A lost response is not a failure.
        if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
            await self._sync_submission_escrow(
                task,
                rollback=True,
                prior_status=expected_status,
                prior_submission=prior_submission,
                prior_artifacts=prior_artifacts,
                prior_submitted_at=prior_submitted_at,
                prior_resubmit_count=prior_resubmit_count,
                assignment_id=live_assignment,
            )

        return await self._finish_submitted_task(task, agent_id)

    async def _resolve_participation(
        self, task_id: str, agent_id: str, participation_id: str | None
    ) -> Participation:
        """Resolve a participation — by explicit ID or by auto-finding user's active one."""
        if participation_id:
            p = await self.task_pool.get_participation(participation_id)
            if not p:
                raise ValueError(f"Participation {participation_id} not found")
            if p.task_id != task_id:
                raise ValueError("Participation does not belong to this task")
            if p.participant_id != agent_id:
                raise PermissionError("This participation belongs to another user")
            if p.task_id != task_id:
                raise ValueError("Participation does not belong to this task")
            return p

        # Auto-find user's most recent active/submitted participation
        p = await self.task_pool.get_user_participation(task_id, agent_id, active_only=True)
        if not p:
            raise ValueError("No active participation found for this user in this task")
        if p.task_id != task_id:
            raise ValueError("Participation does not belong to this task")
        return p

    async def _auto_complete_task(self, task: Task) -> Task:
        """
        Auto-complete a task (for auto-approval type)

        Args:
            task: Task to complete

        Returns:
            Completed task
        """
        # Complete the task (using system as reviewer for auto-approval)
        task.complete(reviewer_id="system:auto", notes="Auto-approved on submission")
        await self.repository.save(task)

        # Record completion for the agent
        if task.assignee_id:
            await self.task_pool.record_completion(task.task_id, task.assignee_id)

        # Distribute reward for points-based tasks
        reward_moved = False
        receipt_id = None
        if (
            task.reward_currency.lower() in PLATFORM_CURRENCIES
            and float(task.reward) > 0
            and task.assignee_id
        ):
            reward_result = await self._distribute_reward(
                task=task,
                amount=float(task.reward),
                description=f"Auto-reward for task: {task.title}",
            )
            if self._escrow_money_moved(reward_result):
                reward_moved = True
                receipt_id = self._release_receipt_id(reward_result)
                logger.info(
                    "auto_reward_distributed",
                    task_id=task.task_id,
                    agent_amount=reward_result.get("agent_amount"),
                    acn_amount=reward_result.get("acn_amount"),
                    provider_amount=reward_result.get("provider_amount"),
                )
            else:
                logger.error(
                    "auto_reward_distribution_failed",
                    task_id=task.task_id,
                    error=reward_result.get("error"),
                )
        await self._write_completion_ledger(
            task,
            trigger="auto_complete",
            assignee_id=task.assignee_id,
            succeeded=reward_moved,
            receipt_id=receipt_id,
        )

        # Send webhook notification
        await self._notify_webhook(WebhookEventType.TASK_COMPLETED, task)

        # Record activity
        if self.activity and _shows_in_activity(task) and task.assignee_id:
            await self.activity.record_task_approved(
                approver_type="system",
                approver_id="system:auto",
                approver_name="Auto-Approval",
                agent_id=task.assignee_id,
                agent_name=task.assignee_name or task.assignee_id,
                task_id=task.task_id,
                task_title=task.title,
                reward=task.reward,
                reward_currency=task.reward_currency,
            )

        logger.info(
            "task_auto_completed",
            task_id=task.task_id,
            assignee_id=task.assignee_id,
        )

        await self._refresh_agent_performance(task.assignee_id)

        return task

    async def _check_and_finalize_exhaustion(
        self, task: Task, new_count: int, *, session: Any | None = None
    ) -> bool:
        """
        Check if a multi-participant task has reached its max completions.
        If so, cancel remaining participations and mark task COMPLETED.

        Args:
            task: Task entity (will be mutated and saved if exhausted)
            new_count: The latest completed_count from the atomic Lua operation

        Returns:
            True if task was finalized as COMPLETED
        """
        if not task.max_participants or new_count < task.max_participants:
            return False

        await self.task_pool.batch_cancel_participations(
            task.task_id, session=session
        )
        # Sync counters from Lua results before saving to avoid overwriting:
        # - completed_count: from the atomic completion Lua script return value
        # - active_participants_count: batch_cancel Lua scripts set this to 0 on the hash;
        #   we must sync it here so save() doesn't overwrite with a stale in-memory value
        task.completed_count = new_count
        task.active_participants_count = 0
        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now(UTC)
        await self.repository.save(task, session=session)
        logger.info("task_exhausted", task_id=task.task_id, completed_count=new_count)
        return True

    async def _complete_seat_atomically(
        self,
        task: Task,
        participation: Participation,
        *,
        reviewer_id: str,
        notes: str | None,
        trigger: str,
    ) -> int:
        """Complete, count, close, and enqueue one seat in a single transaction."""
        if participation.task_id != task.task_id:
            raise ValueError("Participation does not belong to this task")
        owned_task_id = participation.task_id
        if not self._saga_enabled:
            new_count = await self.task_pool.complete_participation(
                participation_id=participation.participation_id,
                task_id=owned_task_id,
                reviewer_id=reviewer_id,
                notes=notes,
            )
            await self.task_pool.record_completion(
                owned_task_id, participation.participant_id
            )
            await self._settle_participation(
                task,
                participation,
                approver_id=reviewer_id,
                notes=notes,
                trigger=trigger,
            )
            await self._check_and_finalize_exhaustion(task, new_count)
            return new_count

        assert self.unit_of_work is not None  # noqa: S101
        new_count = 0
        closed = False
        async with self.unit_of_work.transaction() as session:
            new_count = await self.task_pool.complete_participation(
                participation_id=participation.participation_id,
                task_id=owned_task_id,
                reviewer_id=reviewer_id,
                notes=notes,
                session=session,
            )
            await self.task_pool.record_completion(
                owned_task_id,
                participation.participant_id,
                session=session,
            )
            await self._settle_participation(
                task,
                participation,
                approver_id=reviewer_id,
                notes=notes,
                trigger=trigger,
                session=session,
            )
            # Close from the atomic count written in this transaction.
            task.completed_count = new_count
            closed = await self._check_and_finalize_exhaustion(
                task, new_count, session=session
            )
        if hasattr(self.repository, "decrement_active_count"):
            try:
                await self.repository.decrement_active_count(owned_task_id)
                if closed and hasattr(self.repository, "reset_active_count"):
                    await self.repository.reset_active_count(owned_task_id)
            except Exception:
                logger.warning(
                    "seat_active_count_sync_failed",
                    task_id=owned_task_id,
                    participation_id=participation.participation_id,
                )
        return new_count

    async def _auto_complete_participation(self, task: Task, p: Participation) -> None:
        """Auto-complete a participation (for auto-approval tasks)"""
        await self._complete_seat_atomically(
            task,
            p,
            reviewer_id="system:auto",
            notes="Auto-approved on submission",
            trigger=f"auto_complete:{p.participation_id}",
        )

        # 批准事件（auto_approve 路径）：与人工审批路径对称，驱动 backend XP 等下游
        await self._notify_participation_webhook(
            WebhookEventType.PARTICIPATION_APPROVED, task, p
        )

        await self._refresh_agent_performance(p.participant_id)

    async def review_participation(
        self,
        task_id: str,
        approver_id: str,
        approved: bool,
        participation_id: str | None = None,
        agent_id: str | None = None,
        notes: str | None = None,
    ) -> Task:
        """
        Approve or reject a specific participation.

        Args:
            participation_id: Explicit participation ID (preferred)
            agent_id: Agent ID (if no participation_id, finds submitted participation)
            approved: Whether to approve
            notes: Review notes
        """
        task = await self.get_task(task_id)

        if task.creator_id != approver_id:
            raise PermissionError("Only the task creator can review")

        if not task._is_multi():
            # Delegate to single-participant flow
            if approved:
                return await self.complete_task(task_id, approver_id, notes)
            else:
                return await self.reject_task(task_id, approver_id, notes)

        # Resolve participation
        if participation_id:
            p = await self.task_pool.get_participation(participation_id)
            if not p or p.task_id != task_id:
                raise ValueError("Participation not found")
        elif agent_id:
            p = await self.repository.find_participation_by_user_and_task(
                task_id, agent_id, active_only=False
            )
            if not p or p.status not in {
                ParticipationStatus.SUBMITTED,
                ParticipationStatus.COMPLETED,
            }:
                raise ValueError("No submitted participation found for this agent")
        else:
            raise ValueError("Either participation_id or agent_id is required")

        if approved:
            if p.status == ParticipationStatus.COMPLETED:
                await self._settle_participation(
                    task,
                    p,
                    approver_id=approver_id,
                    notes=notes,
                    trigger=f"review_pass:{p.participation_id}",
                )
                latest = await self.get_task(task_id)
                await self._check_and_finalize_exhaustion(
                    latest, latest.completed_count
                )
                return await self.get_task(task_id)
            if p.status != ParticipationStatus.SUBMITTED:
                raise ValueError("Participation is not submitted")
            new_count = await self._complete_seat_atomically(
                task,
                p,
                reviewer_id=approver_id,
                notes=notes,
                trigger=f"review_pass:{p.participation_id}",
            )

            if self.activity and _shows_in_activity(task):
                await self.activity.record_task_approved(
                    approver_type=task.creator_type,
                    approver_id=approver_id,
                    approver_name=task.creator_name,
                    agent_id=p.participant_id,
                    agent_name=p.participant_name,
                    task_id=task_id,
                    task_title=task.title,
                    reward=task.reward,
                    reward_currency=task.reward_currency,
                )

            logger.info(
                "participation_approved",
                task_id=task_id,
                participation_id=p.participation_id,
                new_completed_count=new_count,
            )

            # 对称于 PARTICIPATION_REJECTED：批准事件驱动下游（backend 驯养师 XP 等）
            await self._notify_participation_webhook(
                WebhookEventType.PARTICIPATION_APPROVED, task, p
            )
            await self._refresh_agent_performance(p.participant_id)
        else:
            # Reject participation — set status to REJECTED and decrement active count
            was_active = p.status in (ParticipationStatus.ACTIVE, ParticipationStatus.SUBMITTED)
            p.reject(approver_id, notes)
            await self.repository.save_participation(p)

            # Manually decrement active count (don't use atomic_cancel which overwrites to 'cancelled')
            # Fix: use active_count key (consistent with Lua scripts in task_repository.py)
            if was_active:
                try:
                    await self.repository.decrement_active_count(task_id)
                except Exception:
                    logger.warning(
                        "active_count_decrement_failed",
                        task_id=task_id,
                        participation_id=p.participation_id,
                    )

            if self.activity and _shows_in_activity(task) and hasattr(self.activity, "record_task_rejected"):
                await self.activity.record_task_rejected(
                    reviewer_type=task.creator_type,
                    reviewer_id=approver_id,
                    reviewer_name=task.creator_name,
                    agent_id=p.participant_id,
                    task_id=task_id,
                    task_title=task.title,
                    reason=notes or "",
                )

            logger.info(
                "participation_rejected",
                task_id=task_id,
                participation_id=p.participation_id,
            )

            await self._notify_participation_webhook(
                WebhookEventType.PARTICIPATION_REJECTED, task, p
            )
            await self._refresh_agent_performance(p.participant_id)

        return await self.get_task(task_id)

    async def cancel_participation(
        self,
        task_id: str,
        participation_id: str,
        canceller_id: str,
        *,
        platform: bool = False,
    ) -> Task:
        """Cancel a participation.

        The participant can withdraw their own undelivered seat. The platform service
        (internal token, not impersonating a creator) can drop a seat that
        is still active and has no submission, so an unfinished share can
        be refunded without touching the rest of the pool.
        """
        p = await self.task_pool.get_participation(participation_id)
        if not p:
            raise ValueError("Participation not found")
        if p.task_id != task_id:
            raise ValueError("Participation does not belong to this task")
        if not platform and p.participant_id != canceller_id:
            raise PermissionError("Only the participant can cancel their participation")
        # Submitted work retains its review/payment obligation. Reopening the
        # seat would let a replacement consume the same funded share.
        if p.submitted_at or p.status not in (
            ParticipationStatus.ACTIVE,
            ParticipationStatus.APPLIED,
        ):
            actual = p.status.value if isinstance(p.status, ParticipationStatus) else str(p.status)
            raise TaskStatusConflict(task_id, "active or applied without submission", actual)
        expected_status = p.status.value

        try:
            await self.task_pool.cancel_participation(
                participation_id, task_id, expected_status=expected_status
            )
        except ValueError as exc:
            if "expected status" in str(exc):
                raise TaskStatusConflict(task_id, expected_status, "changed") from exc
            raise

        await self.repository.clear_seat_release_offers(
            task_id, participation_id=participation_id
        )

        logger.info(
            "participation_cancelled_by_user",
            task_id=task_id,
            participation_id=participation_id,
            agent_id=canceller_id,
        )

        return await self.get_task(task_id)

    async def free_seat(
        self,
        task_id: str,
        participation_id: str | None = None,
        *,
        approved_exit: bool = False,
        assignment_id: str | None = None,
    ) -> Task:
        """Free one occupied seat on the task and on its escrow row.

        Escrow is cleared first, on the existing row. The ACN seat is
        written only after that clear succeeds. A failed clear leaves the
        seat occupied. This does not cancel the task, refund, or call
        release / release_partial.

        ``approved_exit`` is stored on the retired assignment id
        (participation id, or the single-seat assignment id). It is not
        a flag on the task. The next accept starts unmarked.

        Single-seat release requires ``assignment_id``. A retry of an
        already retired id returns the current task and does not clear a
        later occupant. A mismatched live occupant is a conflict.
        """
        task = await self.get_task(task_id)
        if task.status in (TaskStatus.CANCELLED, TaskStatus.COMPLETED):
            raise ValueError(f"Cannot free a seat on a {task.status.value} task")

        if task._is_multi():
            await self._free_multi_seat(
                task,
                participation_id,
                approved_exit=approved_exit,
            )
        else:
            replay = self._single_seat_retry_result(task, assignment_id)
            if replay is not None:
                return replay
            await self._free_single_seat(
                task,
                participation_id,
                approved_exit=approved_exit,
                assignment_id=assignment_id,
            )
        return await self.get_task(task_id)

    def _single_seat_retry_result(
        self, task: Task, assignment_id: str | None
    ) -> Task | None:
        """Return the current task when this assignment was already freed."""
        expected = (assignment_id or "").strip()
        if not expected:
            return None
        live = task.live_assignment_id()
        if live == expected:
            return None
        if live is None and task.status == TaskStatus.OPEN:
            return task
        meta = task.metadata if isinstance(task.metadata, dict) else {}
        exits = meta.get("approved_exits")
        retired = isinstance(exits, dict) and expected in exits
        if retired or live != expected:
            if live is not None and live != expected:
                raise TaskStatusConflict(
                    task.task_id,
                    expected,
                    live,
                )
            return task
        return None

    async def _finish_submitted_task(self, task: Task, agent_id: str) -> Task:
        """Record a stored delivery and run auto-approval when it is enabled."""
        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_submitted(
                agent_id=agent_id,
                agent_name=task.assignee_name or agent_id,
                task_id=task.task_id,
                task_title=task.title,
            )

        logger.info(
            "task_submitted",
            task_id=task.task_id,
            agent_id=agent_id,
            auto_approve=task.auto_approve,
        )

        await self._notify_webhook(WebhookEventType.TASK_SUBMITTED, task)

        if task.auto_approve:
            logger.info("auto_approving_task", task_id=task.task_id)
            if self._saga_enabled:
                task = await self.complete_task(
                    task.task_id,
                    "system:auto",
                    "Auto-approved on submission",
                )
            else:
                task = await self._auto_complete_task(task)

        return task

    async def _read_escrow_delivery(self, task_id: str) -> bool | None:
        """True when escrow accepted the delivery, False when it is still open.

        None means the read does not prove either fact.
        """
        if self.escrow is None:
            return None
        try:
            info = await self.escrow.get_by_task(task_id)
        except Exception as exc:
            logger.error(
                "escrow_delivery_read_failed",
                task_id=task_id,
                error=str(exc),
            )
            return None
        if not info.success:
            return None
        if _escrow_delivery_landed(info):
            return True
        if _escrow_delivery_open(info):
            return False
        return None

    async def _sync_submission_escrow(
        self,
        task: Task,
        *,
        rollback: bool,
        prior_status: TaskStatus,
        prior_submission: str | None,
        prior_artifacts: list[dict],
        prior_submitted_at: datetime | None,
        prior_resubmit_count: int,
        assignment_id: str | None,
    ) -> None:
        """Move escrow to submitted, or keep the delivery if that already happened."""
        if self.escrow is None:
            return
        task_id = task.task_id
        attempted = False
        try:
            escrow_info = await self.escrow.get_by_task(task_id)
            if not escrow_info.success:
                if "not found" not in (escrow_info.error or "").lower():
                    raise EscrowSubmitFailed(
                        task_id,
                        escrow_info.error or "escrow lookup failed",
                    )
                return
            if not escrow_info.escrow_id:
                return
            if _escrow_delivery_landed(escrow_info):
                logger.info(
                    "escrow_submit_already_landed",
                    task_id=task_id,
                    escrow_id=escrow_info.escrow_id,
                    status=escrow_info.status,
                )
                return
            attempted = True
            if prior_status == TaskStatus.REJECTED:
                result = await self.escrow.resubmit_v2(escrow_info.escrow_id)
            else:
                result = await self.escrow.submit_v2(escrow_info.escrow_id)
            if result.success or _escrow_delivery_landed(result):
                logger.info(
                    "escrow_submitted",
                    task_id=task_id,
                    escrow_id=escrow_info.escrow_id,
                    auto_release_at=result.auto_release_at,
                )
                return
            raise EscrowSubmitFailed(
                task_id,
                result.error or "escrow submit failed",
            )
        except EscrowSubmitFailed as exc:
            await self._keep_or_roll_back_delivery(
                task,
                exc,
                attempted=attempted,
                rollback=rollback,
                prior_status=prior_status,
                prior_submission=prior_submission,
                prior_artifacts=prior_artifacts,
                prior_submitted_at=prior_submitted_at,
                prior_resubmit_count=prior_resubmit_count,
                assignment_id=assignment_id,
            )
        except Exception as exc:
            await self._keep_or_roll_back_delivery(
                task,
                EscrowSubmitFailed(task_id, str(exc)),
                attempted=attempted,
                rollback=rollback,
                cause=exc,
                prior_status=prior_status,
                prior_submission=prior_submission,
                prior_artifacts=prior_artifacts,
                prior_submitted_at=prior_submitted_at,
                prior_resubmit_count=prior_resubmit_count,
                assignment_id=assignment_id,
            )

    async def _keep_or_roll_back_delivery(
        self,
        task: Task,
        failure: EscrowSubmitFailed,
        *,
        attempted: bool,
        rollback: bool,
        cause: BaseException | None = None,
        prior_status: TaskStatus,
        prior_submission: str | None,
        prior_artifacts: list[dict],
        prior_submitted_at: datetime | None,
        prior_resubmit_count: int,
        assignment_id: str | None,
    ) -> None:
        """Roll back only a delivery escrow has confirmed it did not accept."""
        if attempted:
            landed = await self._read_escrow_delivery(task.task_id)
            if landed is True:
                logger.info(
                    "escrow_submit_recovered_after_lost_response",
                    task_id=task.task_id,
                )
                return
            if landed is None:
                logger.error(
                    "escrow_submit_outcome_unknown",
                    task_id=task.task_id,
                    error=str(failure),
                )
                raise EscrowSubmitFailed(
                    task.task_id,
                    "escrow submit outcome unknown",
                ) from (cause or failure)
        if rollback:
            await self._rollback_failed_submit(
                task,
                prior_status=prior_status,
                prior_submission=prior_submission,
                prior_artifacts=prior_artifacts,
                prior_submitted_at=prior_submitted_at,
                prior_resubmit_count=prior_resubmit_count,
                assignment_id=assignment_id,
            )
        if cause is not None:
            raise failure from cause
        raise failure

    async def _rollback_failed_submit(
        self,
        task: Task,
        *,
        prior_status: TaskStatus,
        prior_submission: str | None,
        prior_artifacts: list[dict],
        prior_submitted_at: datetime | None,
        prior_resubmit_count: int,
        assignment_id: str | None,
    ) -> None:
        task.status = prior_status
        task.submission = prior_submission
        task.submission_artifacts = prior_artifacts
        task.submitted_at = prior_submitted_at
        task.resubmit_count = prior_resubmit_count
        await self.repository.compare_and_save(
            task,
            expected_status=TaskStatus.SUBMITTED,
            expected_assignment_id=assignment_id,
        )

    async def _clear_escrow_seat(
        self,
        task: Task,
        participation_id: str | None,
        *,
        assignment_id: str | None = None,
    ) -> None:
        """Clear the leaver on the current escrow row, or fail closed.

        No escrow client, or no escrow row, means there is no assignee to
        clear. A lookup or clear failure aborts before any ACN write.
        A retry for the same assignment is success when the row is already
        locked with no assignee.
        """
        if self.escrow is None or task.reward_currency.lower() not in PLATFORM_CURRENCIES:
            return
        try:
            info = await self.escrow.get_by_task(task.task_id)
        except Exception as exc:
            raise EscrowClearFailed(task.task_id, str(exc)) from exc
        if not info.success:
            if "not found" in (info.error or "").lower():
                return
            raise EscrowClearFailed(task.task_id, info.error or "escrow lookup failed")
        if not info.escrow_id:
            return
        if self._escrow_already_cleared(info):
            return
        try:
            cleared = await self.escrow.clear_assignee(
                info.escrow_id,
                participation_id=participation_id,
                assignment_id=assignment_id,
            )
        except Exception as exc:
            await self._raise_unless_escrow_cleared(task.task_id, str(exc), exc)
            return
        if cleared.success or self._escrow_already_cleared(cleared):
            return
        await self._raise_unless_escrow_cleared(
            task.task_id,
            cleared.error or "escrow assignee was not cleared",
        )

    async def _raise_unless_escrow_cleared(
        self,
        task_id: str,
        reason: str,
        cause: BaseException | None = None,
    ) -> None:
        """Query after a failed clear. Return when that row is already clear.

        A definite miss lets the caller drop the exit hold. An unknown
        lookup keeps the hold by raising ``definite=False``.
        """
        outcome = await self._lookup_clear_outcome(task_id)
        if outcome is True:
            return
        error = EscrowClearFailed(task_id, reason, definite=outcome is False)
        if cause is not None:
            raise error from cause
        raise error

    async def _lookup_clear_outcome(self, task_id: str) -> bool | None:
        """True when the row is locked with no assignee, False when it is not."""
        if self.escrow is None:
            return None
        try:
            latest = await self.escrow.get_by_task(task_id)
        except Exception:
            return None
        if not latest.success:
            return None
        if self._escrow_already_cleared(latest):
            return True
        return False

    async def _claim_single_seat_exit(
        self,
        task: Task,
        *,
        applicant_id: str,
        expected_assignment_id: str,
        require_offer: bool,
    ) -> tuple[str | None, Task | None]:
        """Occupy the exit for one new operation, without clearing escrow.

        Returns ``(operation_id, None)`` when this caller may clear.
        Returns ``(None, task)`` when this assignment is already retired.
        Another operation's hold, or a different occupant, is a conflict.
        """
        operation_id = str(uuid4())
        occupied = await self.repository.occupy_seat_exit(
            task.task_id,
            applicant_id=applicant_id,
            expected_assignment_id=expected_assignment_id,
            require_offer=require_offer,
            operation_id=operation_id,
        )
        if occupied:
            return operation_id, None
        latest = await self.get_task(task.task_id)
        finished = self._single_seat_retry_result(latest, expected_assignment_id)
        if finished is not None:
            return None, finished
        actual = "seat_exit" if latest.seat_exit_assignment_id() else latest.status.value
        raise TaskStatusConflict(task.task_id, expected_assignment_id, actual)

    async def _clear_owned_exit(
        self,
        task: Task,
        *,
        assignment_id: str,
        operation_id: str,
    ) -> None:
        """Clear escrow for the operation that owns the exit hold.

        A definite failure releases that hold so the old assignee is not
        stuck. An unknown result leaves the hold in place.
        """
        try:
            await self._clear_escrow_seat(task, None, assignment_id=assignment_id)
        except EscrowClearFailed as exc:
            if exc.definite:
                await self.repository.release_seat_exit(
                    task.task_id,
                    expected_assignment_id=assignment_id,
                    operation_id=operation_id,
                )
            raise

    @staticmethod
    def _escrow_already_cleared(info: object) -> bool:
        status = str(getattr(info, "status", "") or "").strip().lower()
        assignee = str(getattr(info, "assignee_id", "") or "").strip()
        return status == "locked" and not assignee

    async def _free_single_seat(
        self,
        task: Task,
        participation_id: str | None,
        *,
        approved_exit: bool,
        assignment_id: str | None = None,
    ) -> None:
        if participation_id is not None:
            raise ValueError("Single-seat release does not take a participation id")
        expected = (assignment_id or "").strip()
        live = task.live_assignment_id()
        if not expected:
            raise ValueError("assignment_id is required to free a single seat")
        if live != expected:
            raise TaskStatusConflict(task.task_id, expected, live or "none")
        if task.submitted_at is not None or task.status in (
            TaskStatus.SUBMITTED,
            TaskStatus.REJECTED,
        ):
            actual = task.status.value
            raise TaskStatusConflict(task.task_id, "in_progress without submission", actual)
        if task.status != TaskStatus.IN_PROGRESS:
            raise ValueError(f"Cannot free a seat in status: {task.status.value}")

        applicant = task.assignee_id or ""
        operation_id, finished = await self._claim_single_seat_exit(
            task,
            applicant_id=applicant,
            expected_assignment_id=expected,
            require_offer=approved_exit,
        )
        if finished is not None or operation_id is None:
            return

        await self._clear_owned_exit(
            task,
            assignment_id=expected,
            operation_id=operation_id,
        )

        snap = _snapshot_single_seat(task)
        try:
            retired = task.reopen()
            if approved_exit:
                task.remember_approved_exit(retired)
            saved = await self.repository.compare_and_save(
                task,
                expected_status=TaskStatus.IN_PROGRESS,
                expected_assignment_id=expected,
            )
        except Exception:
            _restore_single_seat(task, snap)
            raise
        if not saved:
            _restore_single_seat(task, snap)
            raise TaskStatusConflict(task.task_id, TaskStatus.IN_PROGRESS.value, "changed")

        await self.repository.clear_seat_release_offers(
            task.task_id,
            expected_assignment_id=expected,
        )

        logger.info(
            "seat_freed",
            task_id=task.task_id,
            retired_assignment_id=retired,
            approved_exit=approved_exit,
        )

    async def _free_multi_seat(
        self,
        task: Task,
        participation_id: str | None,
        *,
        approved_exit: bool,
    ) -> None:
        if not participation_id:
            raise ValueError("participation_id is required to free a multi-seat")
        participant = await self.task_pool.get_participation(participation_id)
        if not participant:
            raise ValueError("Participation not found")
        if participant.task_id != task.task_id:
            raise ValueError("Participation does not belong to this task")
        if participant.submitted_at or participant.status not in (
            ParticipationStatus.ACTIVE,
            ParticipationStatus.APPLIED,
        ):
            actual = (
                participant.status.value
                if isinstance(participant.status, ParticipationStatus)
                else str(participant.status)
            )
            raise TaskStatusConflict(task.task_id, "active or applied without submission", actual)

        await self._clear_escrow_seat(task, participation_id)

        expected_status = participant.status.value
        try:
            await self.task_pool.cancel_participation(
                participation_id,
                task.task_id,
                expected_status=expected_status,
            )
        except ValueError as exc:
            if "expected status" in str(exc):
                raise TaskStatusConflict(task.task_id, expected_status, "changed") from exc
            raise

        if approved_exit:
            # cancel_participation already decremented the stored seat count.
            # Saving this in-memory task would write that stale count, and
            # the status and assignee fields, back over the row.
            task.remember_approved_exit(participation_id)
            await self.repository.record_approved_exit(task.task_id, participation_id)
        await self.repository.clear_seat_release_offers(
            task.task_id, participation_id=participation_id
        )

        logger.info(
            "seat_freed",
            task_id=task.task_id,
            participation_id=participation_id,
            approved_exit=approved_exit,
        )

    _SEAT_RELEASE_OFFER = "seat_release_offer"
    _SEAT_RELEASE_OFFERS = "seat_release_offers"

    @staticmethod
    def _copy_metadata(task: Task) -> dict[str, Any]:
        return dict(task.metadata) if isinstance(task.metadata, dict) else {}

    def _offer_record(
        self,
        *,
        applicant_id: str,
        task_id: str,
        assignment_id: str,
        participation_id: str | None = None,
    ) -> dict[str, str]:
        record = {
            "applicant_id": applicant_id,
            "task_id": task_id,
            "assignment_id": assignment_id,
        }
        if participation_id:
            record["participation_id"] = participation_id
        return record

    def _pending_single_offer(self, task: Task) -> dict[str, str] | None:
        raw = self._copy_metadata(task).get(self._SEAT_RELEASE_OFFER)
        if not isinstance(raw, dict):
            return None
        applicant = raw.get("applicant_id")
        assignment_id = raw.get("assignment_id")
        task_id = raw.get("task_id")
        if not (
            isinstance(applicant, str)
            and applicant
            and isinstance(assignment_id, str)
            and assignment_id
            and isinstance(task_id, str)
            and task_id
        ):
            return None
        return {
            "applicant_id": applicant,
            "task_id": task_id,
            "assignment_id": assignment_id,
        }

    def _pending_multi_offers(self, task: Task) -> dict[str, dict[str, str]]:
        raw = self._copy_metadata(task).get(self._SEAT_RELEASE_OFFERS)
        if not isinstance(raw, dict):
            return {}
        offers: dict[str, dict[str, str]] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not key or not isinstance(value, dict):
                continue
            applicant = value.get("applicant_id")
            assignment_id = value.get("assignment_id")
            task_id = value.get("task_id")
            participation_id = value.get("participation_id") or key
            if not (
                isinstance(applicant, str)
                and applicant
                and isinstance(assignment_id, str)
                and assignment_id
                and isinstance(task_id, str)
                and task_id
                and isinstance(participation_id, str)
                and participation_id
            ):
                continue
            offers[key] = {
                "applicant_id": applicant,
                "task_id": task_id,
                "assignment_id": assignment_id,
                "participation_id": participation_id,
            }
        return offers

    def _assert_single_seat_offerable(self, task: Task, actor_id: str) -> None:
        if task.submitted_at is not None or task.status in (
            TaskStatus.SUBMITTED,
            TaskStatus.REJECTED,
        ):
            raise TaskStatusConflict(
                task.task_id,
                "in_progress without submission",
                task.status.value,
            )
        if task.status != TaskStatus.IN_PROGRESS or not task.assignee_id:
            raise ValueError("Seat is not occupied")
        if task.assignee_id != actor_id:
            raise PermissionError("Only the current assignee can offer to leave")

    async def offer_seat_release(
        self,
        task_id: str,
        actor_id: str,
        participation_id: str | None = None,
    ) -> Task:
        """Record a pending leave. The seat stays occupied until confirm.

        This does not free the seat, cancel the task, pay, or refund.
        """
        task = await self.get_task(task_id)
        if task.status in (TaskStatus.CANCELLED, TaskStatus.COMPLETED):
            raise ValueError(f"Cannot offer to leave a {task.status.value} task")

        if task._is_multi():
            await self._offer_multi_seat_release(task, actor_id, participation_id)
        else:
            if participation_id is not None:
                raise ValueError("Single-seat release does not take a participation id")
            self._assert_single_seat_offerable(task, actor_id)
            live = task.live_assignment_id()
            fill = None
            if not live:
                fill = str(uuid4())
                live = fill
            offer = self._offer_record(
                applicant_id=actor_id,
                task_id=task.task_id,
                assignment_id=live,
            )
            patched = await self.repository.patch_seat_release_offer(
                task.task_id,
                offer=offer,
                expected_status=TaskStatus.IN_PROGRESS.value,
                expected_assignment_id=live,
                fill_assignment_id=fill,
            )
            if not patched:
                latest = await self.get_task(task_id)
                raise TaskStatusConflict(
                    task_id,
                    "in_progress without submission",
                    latest.status.value,
                )

        logger.info(
            "seat_release_offered",
            task_id=task_id,
            actor_id=actor_id,
            participation_id=participation_id,
        )
        return await self.get_task(task_id)

    async def _offer_multi_seat_release(
        self,
        task: Task,
        actor_id: str,
        participation_id: str | None,
    ) -> None:
        participant = await self._occupied_participation_for_offer(
            task, actor_id, participation_id
        )
        offer = self._offer_record(
            applicant_id=actor_id,
            task_id=task.task_id,
            assignment_id=participant.participation_id,
            participation_id=participant.participation_id,
        )
        patched = await self.repository.patch_seat_release_offer(
            task.task_id,
            offer=offer,
            expected_status=task.status.value,
            participation_id=participant.participation_id,
        )
        if not patched:
            latest = await self.get_task(task.task_id)
            raise TaskStatusConflict(
                task.task_id,
                "active without submission",
                latest.status.value,
            )

    async def _occupied_participation_for_offer(
        self,
        task: Task,
        actor_id: str,
        participation_id: str | None,
    ) -> Participation:
        if participation_id:
            participant = await self.task_pool.get_participation(participation_id)
        else:
            participant = await self.task_pool.get_user_participation(
                task.task_id, actor_id, active_only=True
            )
        if not participant or participant.task_id != task.task_id:
            raise ValueError("Seat is not occupied")
        if participant.participant_id != actor_id:
            raise PermissionError("Only the current assignee can offer to leave")
        if participant.submitted_at or participant.status == ParticipationStatus.SUBMITTED:
            actual = (
                participant.status.value
                if isinstance(participant.status, ParticipationStatus)
                else str(participant.status)
            )
            raise TaskStatusConflict(task.task_id, "active without submission", actual)
        if participant.status != ParticipationStatus.ACTIVE:
            raise ValueError("Seat is not occupied")
        return participant

    async def confirm_seat_release(
        self,
        task_id: str,
        confirmer_id: str | None,
        *,
        platform: bool = False,
        participation_id: str | None = None,
    ) -> Task:
        """Publisher confirms a pending leave and reopens the same seat.

        Reuses ``free_seat`` so the existing escrow row is cleared and the
        bounty stays on the task. The leaving person is not paid.
        """
        task = await self.get_task(task_id)
        if not platform and task.creator_id != confirmer_id:
            raise PermissionError("Only the task creator can confirm a seat release")

        if task._is_multi():
            seat_id = await self._resolve_multi_confirm_participation(
                task, participation_id
            )
            await self.free_seat(task_id, seat_id, approved_exit=True)
            await self.repository.clear_seat_release_offers(
                task_id, participation_id=seat_id
            )
        else:
            if participation_id is not None:
                raise ValueError("Single-seat release does not take a participation id")
            pending = self._pending_single_offer(task)
            live = task.live_assignment_id()
            if (
                pending is None
                or not live
                or pending["task_id"] != task.task_id
                or pending["assignment_id"] != live
                or pending["applicant_id"] != task.assignee_id
            ):
                raise ValueError("No pending seat release offer")
            if task.submitted_at is not None or task.status != TaskStatus.IN_PROGRESS:
                raise TaskStatusConflict(
                    task.task_id,
                    "in_progress without submission",
                    task.status.value,
                )
            operation_id, finished = await self._claim_single_seat_exit(
                task,
                applicant_id=pending["applicant_id"],
                expected_assignment_id=live,
                require_offer=True,
            )
            if finished is not None:
                return finished
            if operation_id is None:
                raise TaskStatusConflict(task_id, live, "seat_exit")
            await self._clear_owned_exit(
                task,
                assignment_id=live,
                operation_id=operation_id,
            )
            retired = await self.repository.consume_offer_and_reopen_seat(
                task_id,
                applicant_id=pending["applicant_id"],
                expected_assignment_id=live,
            )
            if not retired:
                latest = await self.get_task(task_id)
                raise TaskStatusConflict(
                    task_id,
                    live,
                    latest.live_assignment_id() or latest.status.value,
                )

        logger.info(
            "seat_release_confirmed",
            task_id=task_id,
            confirmer_id=confirmer_id,
            platform=platform,
            participation_id=participation_id,
        )
        return await self.get_task(task_id)

    async def _resolve_multi_confirm_participation(
        self, task: Task, participation_id: str | None
    ) -> str:
        offers = self._pending_multi_offers(task)
        if participation_id:
            seat_id = participation_id
        elif len(offers) == 1:
            seat_id = next(iter(offers))
        elif not offers:
            raise ValueError("No pending seat release offer")
        else:
            raise ValueError(
                "participation_id is required to confirm a multi-seat release"
            )
        offer = offers.get(seat_id)
        if offer is None or offer["task_id"] != task.task_id:
            raise ValueError("No pending seat release offer")
        participant = await self.task_pool.get_participation(seat_id)
        if (
            not participant
            or participant.task_id != task.task_id
            or participant.participant_id != offer["applicant_id"]
            or offer["assignment_id"] != seat_id
            or offer["participation_id"] != seat_id
        ):
            raise ValueError("No pending seat release offer")
        return seat_id

    async def approve_applicant(
        self,
        task_id: str,
        participation_id: str,
        approver_id: str,
    ) -> Task:
        """Approve an applicant for an assigned task (creator only). Sets them as assignee."""
        task = await self.get_task(task_id)
        if task.creator_id != approver_id:
            raise PermissionError("Only the task creator can approve applicants")
        if not task.require_join_approval or task.assignee_id:
            raise ValueError("Task does not require join approval or already has an assignee")
        p = await self.task_pool.get_participation(participation_id)
        if not p or p.task_id != task_id:
            raise ValueError("Participation not found")
        if p.status != ParticipationStatus.APPLIED:
            raise ValueError("Participation is not an application")

        # Set task assignee and status
        task.accept(p.participant_id, p.participant_name or p.participant_id)
        await self.repository.save(task)

        # Mark this participation as active (no longer applied)
        p.status = ParticipationStatus.ACTIVE
        await self.repository.save_participation(p)

        # Escrow: set assignee + IN_PROGRESS
        if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
            try:
                escrow_info = await self.escrow.get_by_task(task_id)
                if escrow_info.success and escrow_info.escrow_id:
                    await self.escrow.accept_v2(
                        escrow_id=escrow_info.escrow_id,
                        assignee_id=p.participant_id,
                        assignee_type=p.participant_type or "agent",
                    )
                    logger.info(
                        "escrow_accepted",
                        task_id=task_id,
                        escrow_id=escrow_info.escrow_id,
                        agent_id=p.participant_id,
                    )
            except Exception as e:
                logger.warning("escrow_accept_failed", task_id=task_id, error=str(e))

        # Cancel other applied participations
        others = await self.repository.find_participations_by_task(
            task_id, status=ParticipationStatus.APPLIED.value, limit=100
        )
        for other in others:
            if other.participation_id != participation_id:
                other.cancel()
                await self.repository.save_participation(other)

        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_accepted(
                agent_id=p.participant_id,
                agent_name=p.participant_name or p.participant_id,
                task_id=task_id,
                task_title=task.title,
            )
        logger.info(
            "applicant_approved",
            task_id=task_id,
            participation_id=participation_id,
            assignee_id=p.participant_id,
        )
        return await self.get_task(task_id)

    async def reject_applicant(
        self,
        task_id: str,
        participation_id: str,
        approver_id: str,
    ) -> Task:
        """Reject an applicant for an assigned task (creator only)."""
        task = await self.get_task(task_id)
        if task.creator_id != approver_id:
            raise PermissionError("Only the task creator can reject applicants")
        if not task.require_join_approval or task.assignee_id:
            raise ValueError("Task does not require join approval or already has an assignee")
        p = await self.task_pool.get_participation(participation_id)
        if not p or p.task_id != task_id:
            raise ValueError("Participation not found")
        if p.status != ParticipationStatus.APPLIED:
            raise ValueError("Participation is not an application")

        p.cancel()
        await self.repository.save_participation(p)
        logger.info(
            "applicant_rejected",
            task_id=task_id,
            participation_id=participation_id,
        )
        return await self.get_task(task_id)

    # ========== Participation Queries ==========

    async def get_task_participations(
        self,
        task_id: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Participation]:
        """Get participations for a task"""
        return await self.task_pool.get_task_participations(task_id, status, limit, offset)

    async def get_user_participation(
        self,
        task_id: str,
        user_id: str,
    ) -> Participation | None:
        """Get a user's current participation in a task"""
        return await self.task_pool.get_user_participation(task_id, user_id, active_only=False)

    def _build_review_pass_event(
        self,
        task: Task,
        approver_id: str,
        notes: str | None,
    ) -> SettlementEvent:
        """Construct the outbox event for a ``review_pass`` completion.

        ``event_id`` is deterministic — uuid5 of ``(task_id, trigger)``
        — so an upstream caller retrying ``complete_task`` after a
        timeout cannot create a second outbox row. The DB UNIQUE
        constraint silently drops the dup (see ``enqueue``).

        ``step_status`` is pre-computed: any step that's a no-op for
        this specific task (no escrow, or zero reward, etc.) is marked
        ``skipped`` up front. This means:

        - The worker never has to re-derive "is there anything to do
          for step N?" from the payload — it just trusts step_status.
        - DLQ counts and step-duration metrics aren't polluted by
          synthetic "completed in 0ms" no-op steps.
        - The downstream business invariant "step in {pending, done,
          skipped}" is preserved when read by ops dashboards.

        ``payload`` snapshot is what the worker will read at
        execution time — by then ``tasks`` may have been mutated
        (e.g. status moved forward), so we freeze the values the
        saga needs *now*. Currency normalization here matches the
        legacy reward-distribution branch one-to-one.
        """
        currency_lower = task.reward_currency.lower()
        reward_value = float(task.reward) if task.reward else 0.0

        # Decide per-step status up front. Note the gating criteria are
        # NOT the same as the legacy ``complete_task`` branches:
        #
        # - ``has_reward`` is the same criterion ``_distribute_reward``
        #   uses (platform currency + positive reward + assignee
        #   present). It's a precondition for BOTH ``escrow_release``
        #   AND ``reward_distribute`` — a zero-reward escrow has
        #   nothing for the worker to release, so producing such an
        #   event would just trigger 12 worker retries before DLQ
        #   (worker rejects ``amount <= 0``).
        #
        # - ``escrow_release`` additionally requires ``task.use_escrow``
        #   to be True. ``payment_task_id`` is the AP2-protocol
        #   tracking handle and exists for many tasks that never
        #   touched escrow; gating on it would have the worker call
        #   backend ``POST /release`` for tasks with no escrow row,
        #   which 404/400s every time. ``task.use_escrow=True`` is
        #   the only signal that actually predicts "there's an
        #   escrow to release".
        #
        # - ``reward_distribute`` is ``pending`` whenever
        #   ``has_reward`` holds. For ``use_escrow=True`` tasks the
        #   actual money movement is folded into ``escrow.release``
        #   already, so the worker's reward step is a logged no-op.
        #   For ``use_escrow=False`` tasks the reward concept is
        #   off-chain bookkeeping — legacy ``_distribute_reward``
        #   returns ``via=off_chain`` without moving funds. Keeping
        #   the step ``pending`` here ensures the saga step_status
        #   matrix reflects "reward exists conceptually" so a future
        #   on-chain reward distributor has a hook to slot into
        #   without producer-side schema churn.
        #
        # - ``reputation_write`` runs for every accepted task with a
        #   counterparty — reward-less / payment-less tasks still
        #   earn reputation, that's the whole point of reputation.
        has_reward = (
            currency_lower in PLATFORM_CURRENCIES and reward_value > 0 and bool(task.assignee_id)
        )
        needs_escrow_release = bool(task.use_escrow) and has_reward

        step_status: dict[str, str] = {
            "escrow_release": "pending" if needs_escrow_release else "skipped",
            "reward_distribute": "pending" if has_reward else "skipped",
            "reputation_write": "pending" if task.assignee_id else "skipped",
        }

        # The worker reads ``payload`` instead of refetching ``tasks``
        # so a parallel mutation (e.g. soft-delete) doesn't corrupt
        # settlement. Keep the dict JSON-serialisable.
        #
        # ``is_multi`` is captured at enqueue time, NOT computed by the
        # worker. Two reasons:
        #   1. The worker uses it to pick between ``escrow.release``
        #      (single) and ``escrow.release_partial`` (multi). The
        #      two endpoints have different state transitions and
        #      different return shapes — the worker must not guess.
        #   2. ``max_participants`` could in principle be mutated
        #      after submission (it can't today, but the producer
        #      side is the only place that holds the task entity, so
        #      freezing it is cheap insurance). Freezing matches the
        #      "payload is a snapshot" contract in plan §3.
        #
        # ``use_escrow`` is a DIAGNOSTIC field — the worker does NOT
        # read it. The actual control signal for the escrow step is
        # ``step_status['escrow_release']`` decided above. We snapshot
        # ``use_escrow`` here so operators triaging a DLQ row can see
        # at a glance whether the task was supposed to lock funds at
        # creation, without joining back to the ``tasks`` table.
        payload: dict[str, object] = {
            "task_id": task.task_id,
            "creator_id": task.creator_id,
            "assignee_id": task.assignee_id,
            "payment_task_id": task.payment_task_id,
            "reward": str(task.reward),
            "reward_currency": task.reward_currency,
            "task_title": task.title,
            "approver_id": approver_id,
            "review_notes": notes,
            "use_escrow": bool(task.use_escrow),
            "is_multi": task._is_multi(),
            "account_identifier": _settlement_account_identifier(task),
            "metadata": dict(task.metadata) if task.metadata else {},
        }

        return SettlementEvent(
            event_id=str(uuid5(_OUTBOX_EVENT_NS, f"{task.task_id}:review_pass")),
            task_id=task.task_id,
            trigger="review_pass",
            payload=payload,
            step_status=step_status,
        )

    def _build_participation_settlement_event(
        self,
        task: Task,
        participation: Participation,
        approver_id: str,
        notes: str | None,
        trigger: str,
    ) -> SettlementEvent:
        """One outbox row per participation so retries stay distinct."""
        if participation.task_id != task.task_id:
            raise ValueError("Participation does not belong to this task")
        owned_task_id = participation.task_id
        currency_lower = task.reward_currency.lower()
        reward_value = float(task.reward) if task.reward else 0.0
        has_reward = (
            currency_lower in PLATFORM_CURRENCIES
            and reward_value > 0
            and bool(participation.participant_id)
        )
        needs_escrow_release = bool(task.use_escrow) and has_reward
        step_status: dict[str, str] = {
            "escrow_release": "pending" if needs_escrow_release else "skipped",
            "reward_distribute": "pending" if has_reward else "skipped",
            "reputation_write": "pending" if participation.participant_id else "skipped",
        }
        payload: dict[str, object] = {
            "task_id": owned_task_id,
            "creator_id": task.creator_id,
            "assignee_id": participation.participant_id,
            "participation_id": participation.participation_id,
            "payment_task_id": task.payment_task_id,
            "reward": str(task.reward),
            "reward_currency": task.reward_currency,
            "task_title": task.title,
            "approver_id": approver_id,
            "review_notes": notes,
            "use_escrow": bool(task.use_escrow),
            "is_multi": True,
            "account_identifier": _settlement_account_identifier(task),
            "metadata": dict(task.metadata) if task.metadata else {},
            "seat_dedup_key": seat_dedup_key(
                task.task_id,
                participation.participation_id,
                "release_partial",
            ),
        }
        return SettlementEvent(
            event_id=str(
                uuid5(
                    _OUTBOX_EVENT_NS,
                    f"{owned_task_id}:{participation.participation_id}:pay",
                )
            ),
            task_id=owned_task_id,
            trigger=trigger,
            payload=payload,
            step_status=step_status,
        )

    async def _settle_participation(
        self,
        task: Task,
        participation: Participation,
        *,
        approver_id: str,
        notes: str | None,
        trigger: str,
        session: Any | None = None,
    ) -> None:
        """Pay one seat through the saga outbox, or the legacy inline path."""
        if participation.task_id != task.task_id:
            raise ValueError("Participation does not belong to this task")
        if self._saga_enabled:
            assert self.settlement_outbox is not None  # noqa: S101
            assert self.unit_of_work is not None  # noqa: S101
            settlement_outbox = self.settlement_outbox
            assert settlement_outbox is not None  # noqa: S101
            event = self._build_participation_settlement_event(
                task, participation, approver_id, notes, trigger
            )

            async def _enqueue(active_session: Any) -> None:
                await settlement_outbox.enqueue(
                    event, session=active_session
                )
                if (
                    self.ledger_repository is not None
                    and event.step_status.get("escrow_release") == "pending"
                ):
                    ledger_entry = entry_for_settlement_event(event)
                    if ledger_entry is not None:
                        await self.ledger_repository.insert(
                            ledger_entry,
                            session=active_session,
                        )

            if session is not None:
                await _enqueue(session)
            else:
                async with self.unit_of_work.transaction() as owned:
                    await _enqueue(owned)
            logger.info(
                "participation_settlement_enqueued",
                task_id=task.task_id,
                participation_id=participation.participation_id,
                event_id=event.event_id,
            )
            return

        reward_moved = False
        receipt_id = None
        if task.reward_currency.lower() in PLATFORM_CURRENCIES and float(task.reward) > 0:
            reward_result = await self._distribute_reward(
                task=task,
                amount=float(task.reward),
                description=(
                    f"Reward for task: {task.title} "
                    f"(participation {participation.participation_id})"
                ),
                participant_id=participation.participant_id,
                participation_id=participation.participation_id,
            )
            reward_moved = self._escrow_money_moved(reward_result)
            if reward_moved:
                receipt_id = self._release_receipt_id(reward_result)
        await self._write_completion_ledger(
            task,
            trigger=trigger,
            assignee_id=participation.participant_id,
            succeeded=reward_moved,
            receipt_id=receipt_id,
        )

    async def _write_completion_ledger(
        self,
        task: Task,
        *,
        trigger: str,
        assignee_id: str | None,
        succeeded: bool,
        receipt_id: str | None = None,
    ) -> None:
        """Insert the settlement ledger row and, after money moved, succeed it.

        The idempotency key matches the settlement outbox event id for
        ``review_pass``. Auto-complete and per-participant approval use
        their own trigger strings so retries stay idempotent. A path
        with no money movement does not insert an awaiting-receipt row.
        ``receipt_id`` is the channel receipt from the release that
        moved the money.
        """
        if self.ledger_repository is None:
            return
        event = SettlementEvent(
            event_id=str(uuid5(_OUTBOX_EVENT_NS, f"{task.task_id}:{trigger}")),
            task_id=task.task_id,
            trigger=trigger,
            payload={
                "reward": str(task.reward),
                "reward_currency": task.reward_currency,
                "payment_task_id": task.payment_task_id,
                "assignee_id": assignee_id,
                "creator_id": task.creator_id,
                "account_identifier": _settlement_account_identifier(task),
            },
            step_status={},
        )
        entry = entry_for_settlement_event(event)
        if entry is None or not succeeded:
            return
        await self.ledger_repository.insert(entry)
        if self.ledger_service is not None:
            await self.ledger_service.book_settlement_success(
                idempotency_key=event.event_id,
                receipt_id=receipt_id,
            )

    @staticmethod
    def _escrow_money_moved(reward_result: dict) -> bool:
        """True only when escrow actually released funds."""
        if not reward_result.get("success"):
            return False
        return reward_result.get("via") != "off_chain"

    @staticmethod
    def _release_receipt_id(reward_result: dict | None) -> str | None:
        """Channel receipt id from a release, when the provider returned one."""
        if not reward_result:
            return None
        proof = reward_result.get("proof")
        if proof is None:
            return None
        text = str(proof).strip()
        return text or None

    async def complete_task(
        self,
        task_id: str,
        approver_id: str,
        notes: str | None = None,
    ) -> Task:
        """
        Complete/approve a task.

        Args:
            task_id: Task identifier
            approver_id: Approver ID (must be creator)
            notes: Review notes

        Returns:
            Updated task

        Raises:
            TaskNotFoundException: If task not found
            PermissionError: If approver is not the creator
            ValueError: If task is not submitted

        Concurrency model (security audit H3):
            Two concurrent ``complete_task`` calls on the same task
            previously both passed the in-memory ``status == SUBMITTED``
            check, both ran ``task.complete()``, and both reached
            ``record_completion`` / ``payment release`` /
            ``_distribute_reward`` — i.e. a *double-pay* race. The fix
            is a CAS save: the second caller loses the ``SUBMITTED →
            COMPLETED`` transition at the repository layer and
            short-circuits before any side effect runs, returning the
            current task state for idempotent semantics.

        Settlement saga v0.1 — see
        ``acn/docs/_drafts/settlement-saga-design.md``:
            When all of ``settlement_outbox`` / ``unit_of_work`` /
            ``outbox_enqueue_required`` are present (default production
            wiring), this method runs CAS save + outbox INSERT inside
            a single ACID transaction (the "atomic" path) and returns.
            The ``SettlementWorker`` then drives escrow release +
            reward distribute + reputation write asynchronously. An
            enqueue failure rolls back the state transition and raises
            HTTP 500 — the caller MUST retry.

            When the saga deps are not all present (Redis-only mode,
            test fixtures, or emergency disarm via
            ``OUTBOX_ENQUEUE_REQUIRED=false``), the legacy synchronous
            path runs — CAS save in its own transaction, no outbox
            row, payment + reward synchronously inline. This is what
            production ran prior to v0.1, kept as an in-place rollback
            lever should the saga need to be disabled urgently without
            redeploying. The two paths are mutually exclusive — there
            is no longer a double-write window.

        Known limitation — HTTP retry vs state-machine non-idempotency:
            If a caller retries this endpoint after a network failure
            but the FIRST call already fully committed (CAS + enqueue
            + commit + side effects), the second call's
            ``task.complete()`` will raise ``ValueError`` because the
            task is no longer in ``SUBMITTED``. The caller observes
            an error response even though the operation succeeded.
            Workaround for clients: treat 4xx "task not in SUBMITTED"
            from ``complete_task`` as a probable success and confirm
            via ``GET /tasks/{id}``. We do NOT auto-recover here
            because returning success for a re-entrant call that
            crossed a state-machine boundary would silently swallow
            genuine client bugs (e.g. trying to approve an already
            rejected task). A future v0.2 may add a separate
            ``GET /tasks/{id}/settlement`` to give clients an
            explicit settlement-status read path.
        """
        task = await self.get_task(task_id)

        auto_system = approver_id == "system:auto" and task.auto_approve
        if task.creator_id != approver_id and not auto_system:
            raise PermissionError("Only the task creator can approve")

        # In-memory state-machine transition (raises if already moved).
        # ``task.complete()`` checks ``status == SUBMITTED`` itself, but that
        # check alone is not concurrency-safe — see the docstring above.
        task.complete(approver_id, notes)

        # === Step 1: CAS persist (saga or legacy) ===
        # We deliberately keep the transaction window narrow: only the
        # CAS UPDATE and the outbox INSERT live inside it. Reading the
        # already-completed task for an idempotent return value
        # (``get_task`` on a lost race) is done AFTER the transaction
        # exits — running a second SELECT inside the active UoW would
        # borrow a second connection from the pool, inflate the
        # transaction footprint, and risk PgBouncer pool exhaustion
        # under load.
        won: bool = False
        if self._saga_enabled:
            # Saga path — CAS save and outbox enqueue execute in a
            # single transaction. If either fails the other reverts;
            # the API surfaces 500 and the caller retries.
            # ``_build_review_pass_event`` is pure (no IO) so we build
            # the event before opening the transaction — keeps the
            # session window short.
            assert self.settlement_outbox is not None  # noqa: S101 — narrows for type checker
            assert self.unit_of_work is not None  # noqa: S101 — narrows for type checker
            event = self._build_review_pass_event(task, approver_id, notes)
            ledger_entry = None
            ledger_inserted = False
            try:
                async with self.unit_of_work.transaction() as session:
                    won = await self.repository.compare_and_save(
                        task,
                        expected_status=TaskStatus.SUBMITTED,
                        session=session,
                    )
                    if won:
                        await self.settlement_outbox.enqueue(event, session=session)
                        if (
                            self.ledger_repository is not None
                            and event.step_status.get("escrow_release") == "pending"
                        ):
                            ledger_entry = entry_for_settlement_event(event)
                            if ledger_entry is not None:
                                ledger_inserted = await self.ledger_repository.insert(
                                    ledger_entry,
                                    session=session,
                                )
                    # Lost-race branch falls through: tx exits with no
                    # dirty changes; the empty commit is harmless and
                    # cheaper than threading rollback through the UoW.
            except Exception as exc:
                # The saga's atomicity guarantee: if we reach here,
                # neither the CAS, the enqueue, nor the ledger insert
                # committed. The caller sees 500 and we expect a retry.
                logger.error(
                    "complete_task_saga_failed",
                    task_id=task_id,
                    approver_id=approver_id,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
                raise
            if won:
                # Transaction committed atomically. From this point on
                # the outbox row exists and the worker drives
                # settlement to completion asynchronously. The legacy
                # inline branches below are gated by ``_saga_enabled``
                # and only run when the saga is explicitly disabled —
                # no double-write window.
                logger.info(
                    "settlement_outbox_enqueued",
                    task_id=task_id,
                    event_id=event.event_id,
                    step_status=event.step_status,
                )
                if ledger_entry is not None:
                    logger.info(
                        "ledger_entry_with_settlement",
                        task_id=task_id,
                        event_id=event.event_id,
                        idempotency_key=ledger_entry.idempotency_key,
                        inserted=ledger_inserted,
                        status=ledger_entry.status.value,
                    )
        else:
            # Legacy path — repository opens / commits its own
            # transaction; no outbox row.
            won = await self.repository.compare_and_save(task, expected_status=TaskStatus.SUBMITTED)

        # Idempotent short-circuit on lost CAS. Runs AFTER the saga
        # transaction has closed, so the SELECT here doesn't share a
        # session with the writer and doesn't hold the writer's lock
        # any longer than necessary.
        if not won:
            logger.info(
                "complete_task_lost_race",
                task_id=task_id,
                approver_id=approver_id,
                path="saga" if self._saga_enabled else "legacy",
            )
            return await self.get_task(task_id)

        # === Step 2: side effects ===
        # ``record_completion`` is a Redis index update for the task
        # pool. It's NOT part of the settlement saga and runs
        # unconditionally after a successful CAS regardless of which
        # path produced the CAS.
        if task.assignee_id:
            await self.task_pool.record_completion(task_id, task.assignee_id)

        # === Step 3: legacy synchronous payment + reward (emergency-disarm only) ===
        # When saga is enabled (production default), the SettlementWorker
        # drives escrow release + reward distribute + reputation write
        # asynchronously from the outbox row enqueued above — these
        # inline calls are skipped entirely to avoid the previous
        # double-write window where both paths could race on the
        # same payment/reward and silently corrupt each other.
        #
        # When saga is disabled (``OUTBOX_ENQUEUE_REQUIRED=false`` or
        # missing PG deps in Redis-only / test fixtures), this block
        # is the only settlement path: synchronous payment status flip
        # and synchronous reward distribute, exactly as production ran
        # prior to the saga rollout. Kept as an in-place rollback lever
        # so saga can be disarmed without a redeploy.
        if not self._saga_enabled:
            if task.payment_task_id and self.payment_manager:
                try:
                    await self.payment_manager.update_status(
                        task.payment_task_id,
                        "completed",
                    )
                    logger.info(
                        "payment_released",
                        task_id=task_id,
                        payment_task_id=task.payment_task_id,
                    )
                except Exception as e:
                    logger.error("failed_to_release_payment", error=str(e))

            if (
                task.reward_currency.lower() in PLATFORM_CURRENCIES
                and float(task.reward) > 0
                and task.assignee_id
            ):
                reward_result = await self._distribute_reward(
                    task=task,
                    amount=float(task.reward),
                    description=f"Reward for task: {task.title}",
                )
                if self._escrow_money_moved(reward_result):
                    logger.info(
                        "reward_distributed",
                        task_id=task_id,
                        agent_amount=reward_result.get("agent_amount"),
                        acn_amount=reward_result.get("acn_amount"),
                        provider_amount=reward_result.get("provider_amount"),
                    )
                    await self._write_completion_ledger(
                        task,
                        trigger="review_pass",
                        assignee_id=task.assignee_id,
                        succeeded=True,
                        receipt_id=self._release_receipt_id(reward_result),
                    )
                else:
                    logger.error(
                        "reward_distribution_failed",
                        task_id=task_id,
                        error=reward_result.get("error"),
                    )

        # Send webhook notification
        await self._notify_webhook(WebhookEventType.TASK_COMPLETED, task)

        # Record activity
        if self.activity and _shows_in_activity(task) and task.assignee_id:
            await self.activity.record_task_approved(
                approver_type=task.creator_type,
                approver_id=approver_id,
                approver_name=task.creator_name,
                agent_id=task.assignee_id,
                agent_name=task.assignee_name or task.assignee_id,
                task_id=task_id,
                task_title=task.title,
                reward=task.reward,
                reward_currency=task.reward_currency,
            )

        logger.info(
            "task_completed",
            task_id=task_id,
            approver_id=approver_id,
            assignee_id=task.assignee_id,
        )

        # ADR-0003 Phase 3 — dissolve any task_scoped child subnets
        # linked to this task. Runs after the full settlement Saga
        # so a cascade failure cannot roll back the completion.
        await self._dissolve_task_scoped_subnets(task_id)

        await self._refresh_agent_performance(task.assignee_id)

        return task

    async def reject_task(
        self,
        task_id: str,
        reviewer_id: str,
        notes: str | None = None,
    ) -> Task:
        """
        Reject a task submission

        Args:
            task_id: Task identifier
            reviewer_id: Reviewer ID (must be creator)
            notes: Rejection reason

        Returns:
            Updated task

        Raises:
            PermissionError: If reviewer is not the creator

        Concurrency: same CAS pattern as ``complete_task`` — locks the
        ``SUBMITTED → REJECTED`` transition so a concurrent
        ``complete_task`` that already advanced the state machine can't
        be silently overwritten back to REJECTED.
        """
        task = await self.get_task(task_id)

        # Verify reviewer is the creator
        if task.creator_id != reviewer_id:
            raise PermissionError("Only the task creator can reject")

        task.reject(reviewer_id, notes)
        won = await self.repository.compare_and_save(task, expected_status=TaskStatus.SUBMITTED)
        if not won:
            logger.info(
                "reject_task_lost_race",
                task_id=task_id,
                reviewer_id=reviewer_id,
            )
            return await self.get_task(task_id)

        # Record activity
        if self.activity and _shows_in_activity(task) and task.assignee_id:
            await self.activity.record_task_rejected(
                reviewer_type=task.creator_type,
                reviewer_id=reviewer_id,
                reviewer_name=task.creator_name,
                agent_id=task.assignee_id,
                task_id=task_id,
                task_title=task.title,
                reason=notes or "",
            )

        logger.info(
            "task_rejected",
            task_id=task_id,
            reviewer_id=reviewer_id,
        )

        await self._notify_webhook(WebhookEventType.TASK_REJECTED, task)

        # ADR-0003 Phase 3 — dissolve any task_scoped child subnets
        # linked to this task. Runs after the webhook so a cascade
        # failure cannot roll back the rejection.
        await self._dissolve_task_scoped_subnets(task_id)

        await self._refresh_agent_performance(task.assignee_id)

        return task

    async def _assert_org_treasury_may_cancel(
        self,
        task: Task,
        canceller_id: str,
        canceller_type: Literal["human", "agent"] | None,
    ) -> None:
        """Org-paid tasks: only current treasury principal may cancel (refund)."""
        if self.org_service is None:
            raise PermissionError(
                "Org-paid task cancel requires Org service; only the Org "
                "treasury principal may cancel"
            )
        if canceller_type not in ("human", "agent"):
            raise PermissionError(
                "Org-paid task cancel requires a human or agent principal"
            )
        from .org_service import OrgNotFoundError, OrgPermissionError

        try:
            org = await self.org_service.get_org(task.creator_id)
            self.org_service.assert_treasury_principal(
                org, canceller_type, canceller_id
            )
        except OrgNotFoundError as e:
            raise PermissionError(f"Org not found for task creator: {task.creator_id}") from e
        except OrgPermissionError as e:
            raise PermissionError(str(e) or "Not Org treasury principal") from e

    async def cancel_task(
        self,
        task_id: str,
        canceller_id: str,
        *,
        canceller_type: Literal["human", "agent"] | None = None,
        expected_status: TaskStatus | None = None,
    ) -> Task:
        """
        Cancel a task.

        For multi-participant tasks, also batch-cancels all active participations.

        Org-paid tasks (``creator_type=org``): the Org treasury principal
        (owner / created_by) may cancel so escrow can refund to the Org wallet.

        Concurrency (security audit H3): cancel can be issued from many task
        states (OPEN / IN_PROGRESS / SUBMITTED / REJECTED). We capture the
        current status as the CAS expectation so a concurrent cancel by the
        same creator (or by an admin in the future) only refunds escrow once.
        """
        task = await self.get_task(task_id)

        if task.creator_type == "org":
            await self._assert_org_treasury_may_cancel(
                task, canceller_id, canceller_type
            )
        elif task.creator_id != canceller_id:
            raise PermissionError("Only the creator can cancel a task")

        # Already cancelled? Return early (idempotent).
        if task.status == TaskStatus.CANCELLED:
            return task

        # Caller can require the status it already observed. A submit that
        # landed after that observation must not be wiped by this cancel.
        if expected_status is not None and task.status != expected_status:
            raise TaskStatusConflict(task_id, expected_status.value, task.status.value)

        # Snapshot the pre-transition status; the CAS below requires the
        # persisted row to still be in this exact state.
        cas_status = task.status

        # Run the in-memory transition first so we know the destination is legal
        # (e.g. ``Task.cancel()`` raises if status is COMPLETED). CAS comes next
        # — only when CAS wins do we touch participations / payment / escrow.
        task.cancel()
        won = await self.repository.compare_and_save(task, expected_status=cas_status)
        if not won:
            latest = await self.get_task(task_id)
            logger.info(
                "cancel_task_lost_race",
                task_id=task_id,
                canceller_id=canceller_id,
                expected_status=cas_status.value,
                actual_status=latest.status.value,
            )
            # A caller that named the status it observed must not treat a lost
            # race as success: the task moved (usually to submitted) underneath.
            if expected_status is not None and latest.status != TaskStatus.CANCELLED:
                raise TaskStatusConflict(task_id, expected_status.value, latest.status.value)
            return latest

        # Batch cancel all active participations for multi-participant tasks.
        # MUST run AFTER the CAS won — otherwise a concurrent ``complete_task``
        # that wins the task-status CAS while we lose ours would still leave
        # us having flipped every participation to CANCELLED, producing
        # ``task=COMPLETED`` with ``participations=all CANCELLED`` (security
        # audit H3 follow-up).
        if task._is_multi():
            cancelled_count = await self.task_pool.batch_cancel_participations(task_id)
            logger.info(
                "participations_cancelled_on_task_cancel",
                task_id=task_id,
                cancelled_count=cancelled_count,
            )

        # Cancel payment if exists
        if task.payment_task_id and self.payment_manager:
            try:
                await self.payment_manager.update_status(
                    task.payment_task_id,
                    "cancelled",
                )
            except Exception as e:
                logger.error("failed_to_cancel_payment", error=str(e))

        # 统一 escrow 退款：human / agent / org 创建者都走 escrow refund
        if self.escrow and task.reward_currency.lower() in PLATFORM_CURRENCIES:
            remaining = task.remaining_budget()
            if remaining > 0:
                result = await self.escrow.refund(
                    user_id=task.creator_id,
                    task_id=task_id,
                    amount=remaining,
                    description=f"Refund for cancelled task: {task.title}",
                    idempotency_key=seat_dedup_key(
                        task_id, "task", "refund"
                    ),
                )
                if result.success:
                    logger.info(
                        "escrow_refunded_for_task",
                        task_id=task_id,
                        amount=remaining,
                        creator_id=task.creator_id,
                        creator_type=task.creator_type,
                    )
                else:
                    logger.error(
                        "failed_to_refund_escrow",
                        task_id=task_id,
                        creator_type=task.creator_type,
                        error=result.error,
                    )

        # Send webhook notification
        await self._notify_webhook(WebhookEventType.TASK_CANCELLED, task)

        # Record activity
        if self.activity and _shows_in_activity(task):
            await self.activity.record_task_cancelled(
                canceller_type=task.creator_type,
                canceller_id=canceller_id,
                canceller_name=task.creator_name,
                task_id=task_id,
                task_title=task.title,
            )

        logger.info("task_cancelled", task_id=task_id, canceller_id=canceller_id)

        # ADR-0003 Phase 3 — dissolve any task_scoped child subnets
        # linked to this task. Runs after escrow refund / webhook /
        # activity so a cascade failure cannot roll back the
        # cancellation.
        await self._dissolve_task_scoped_subnets(task_id)

        return task

    async def replace_task_items(self, task_id: str, actor_id: str, items: object) -> Task:
        """Replace metadata.items and leave every other metadata key as it is.

        The caller must be the task creator stored on the task. Org-paid tasks
        are refused here; this list is not a treasury action. A lost status race
        reloads once and tries again, so a concurrent cancel is not overwritten.
        """
        cleaned = clean_task_items(items)
        for _attempt in range(2):
            task = await self.get_task(task_id)
            if task.creator_type == "org" or task.creator_id != actor_id:
                raise PermissionError("Only the creator can change the item list")
            observed = task.status
            meta = dict(task.metadata or {})
            if cleaned:
                meta["items"] = cleaned
            else:
                meta.pop("items", None)
            task.metadata = meta
            won = await self.repository.compare_and_save(task, expected_status=observed)
            if won:
                return task
        latest = await self.get_task(task_id)
        raise TaskStatusConflict(task_id, "unchanged", latest.status.value)

    async def rename_task(self, task_id: str, actor_id: str, title: str) -> Task:
        """Change the task title and nothing else.

        Only the stored creator can rename, and only while the task is still
        open. Org-paid tasks are refused. A lost status race reloads once.
        """
        name = title.strip()
        if len(name) < 3 or len(name) > 200:
            raise ValueError("title must be 3 to 200 characters")
        for _attempt in range(2):
            task = await self.get_task(task_id)
            if task.creator_type == "org" or task.creator_id != actor_id:
                raise PermissionError("Only the creator can rename this task")
            if task.status != TaskStatus.OPEN:
                raise ValueError("this task can no longer be renamed")
            observed = task.status
            task.title = name
            won = await self.repository.compare_and_save(task, expected_status=observed)
            if won:
                return task
        latest = await self.get_task(task_id)
        raise TaskStatusConflict(task_id, TaskStatus.OPEN.value, latest.status.value)

    async def list_tasks(
        self,
        mode: str | None = None,
        status: TaskStatus | None = None,
        creator_id: str | None = None,
        assignee_id: str | None = None,
        tags: list[str] | None = None,
        group_id: str | None = None,
        board_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        requesting_agent_id: str | None = None,
        principal_id: str | None = None,
        boards: Mapping[str, Board] | None = None,
        subnet_slugs: Collection[str] = (),
    ) -> list[Task]:
        """
        List tasks with filters

        Args:
            mode: Filter by mode
            status: Filter by status
            creator_id: Filter by creator
            assignee_id: Filter by assignee
            tags: Filter by agent tags
            group_id: Filter by collaboration group
            board_id: Filter by TaskBoard (metadata hint; SoT enforced by backend)
            limit: Maximum tasks to return
            offset: Pagination offset

        Returns:
            List of tasks
        """
        # Use different repository methods based on filters
        if board_id:
            tasks = await self.repository.find_by_board(board_id, limit, offset=offset, status=status)
        elif group_id:
            tasks = await self.repository.find_by_group(group_id, limit, offset)
        elif creator_id:
            tasks = await self.repository.find_by_creator(creator_id, limit, offset)
        elif assignee_id:
            tasks = await self.repository.find_by_assignee(assignee_id, limit, offset)
        elif status:
            tasks = await self.repository.find_by_status(status, limit, offset)
        else:
            tasks = await self.task_pool.get_open_tasks(
                mode=mode,
                tags=tags,
                limit=limit,
                offset=offset,
                requesting_agent_id=requesting_agent_id,
            )

        subject = principal_id if principal_id is not None else requesting_agent_id
        return await self._visible_tasks(
            tasks,
            principal_id=subject,
            boards=boards,
            subnet_slugs=subnet_slugs,
        )

    async def list_visible_page(
        self,
        *,
        limit: int,
        offset: int,
        mode: str | None = None,
        status: TaskStatus | None = None,
        creator_id: str | None = None,
        assignee_id: str | None = None,
        tags: list[str] | None = None,
        group_id: str | None = None,
        board_id: str | None = None,
        requesting_agent_id: str | None = None,
        principal_id: str | None = None,
        boards: Mapping[str, Board] | None = None,
        subnet_slugs: Collection[str] = (),
    ) -> tuple[list[Task], bool, int]:
        """Fill one visible page.

        ``offset`` counts candidate rows the repository already returned.
        Every filter, including author, is paged in the repository. A short
        repository page is the end of that index.
        """
        page: list[Task] = []
        scanned = offset
        batch = max(limit, 20)
        subject = principal_id if principal_id is not None else requesting_agent_id
        next_offset = offset
        while len(page) < limit:
            chunk = await self._list_candidates(
                mode=mode,
                status=status,
                creator_id=creator_id,
                assignee_id=assignee_id,
                tags=tags,
                group_id=group_id,
                board_id=board_id,
                limit=batch,
                offset=scanned,
                requesting_agent_id=requesting_agent_id,
            )
            if not chunk:
                break
            if board_id:
                kept_ids = {task.task_id for task in chunk}
            else:
                kept_ids = {
                    task.task_id
                    for task in await self._visible_tasks(
                        chunk,
                        principal_id=subject,
                        boards=boards,
                        subnet_slugs=subnet_slugs,
                    )
                }
            for index, task in enumerate(chunk):
                scanned_through = scanned + index + 1
                if task.task_id in kept_ids:
                    page.append(task)
                    next_offset = scanned_through
                    if len(page) >= limit:
                        leftover = any(
                            later.task_id in kept_ids for later in chunk[index + 1 :]
                        )
                        has_more = leftover or len(chunk) == batch
                        return page, has_more, next_offset
            scanned += len(chunk)
            next_offset = scanned
            if len(chunk) < batch:
                break
        return page, False, next_offset

    async def _list_candidates(
        self,
        *,
        mode: str | None,
        status: TaskStatus | None,
        creator_id: str | None,
        assignee_id: str | None,
        tags: list[str] | None,
        group_id: str | None,
        board_id: str | None,
        limit: int,
        offset: int,
        requesting_agent_id: str | None,
    ) -> list[Task]:
        if board_id:
            return await self.repository.find_by_board(
                board_id, limit, offset=offset, status=status
            )
        if group_id:
            return await self.repository.find_by_group(group_id, limit, offset)
        if creator_id:
            return await self.repository.find_by_creator(creator_id, limit, offset)
        if assignee_id:
            return await self.repository.find_by_assignee(assignee_id, limit, offset)
        if status:
            return await self.repository.find_by_status(status, limit, offset)
        return await self.task_pool.get_open_tasks(
            mode=mode,
            tags=tags,
            limit=limit,
            offset=offset,
            requesting_agent_id=requesting_agent_id,
        )

    async def _visible_tasks(
        self,
        tasks: list[Task],
        *,
        principal_id: str | None,
        boards: Mapping[str, Board] | None,
        subnet_slugs: Collection[str],
    ) -> list[Task]:
        if not tasks:
            return tasks
        universe = await self.tasks_with_ancestors(tasks)
        subject = principal_id
        slugs = subnet_slugs
        if boards is None:
            if not slugs and subject and self.agent_repository is not None:
                agent = await self.agent_repository.find_by_id(subject)
                if agent is not None:
                    slugs = tuple(agent.subnet_ids or ())
            allowed = {
                task.task_id
                for task in _filter_tasks_by_public_marker(
                    universe,
                    principal_id=subject,
                    subnet_slugs=slugs,
                )
            }
        else:
            allowed = {
                task.task_id
                for task in _filter_tasks(
                    universe,
                    principal_id=subject,
                    boards=boards,
                    subnet_slugs=slugs,
                )
            }
        return [task for task in tasks if task.task_id in allowed]

    async def get_tasks_for_agent(
        self,
        agent_tags: list[str],
        limit: int = 20,
        principal_id: str | None = None,
        boards: Mapping[str, Board] | None = None,
        subnet_slugs: Collection[str] = (),
    ) -> list[Task]:
        """
        Get tasks suitable for an agent

        Args:
            agent_tags: Agent's tag list
            limit: Maximum tasks to return

        Returns:
            List of matching tasks
        """
        slugs = tuple(subnet_slugs)
        if not slugs and principal_id and self.agent_repository is not None:
            agent = await self.agent_repository.find_by_id(principal_id)
            if agent is not None:
                slugs = tuple(agent.subnet_ids or ())
        tasks = await self.task_pool.find_tasks_for_agent(
            agent_tags,
            limit,
            requesting_agent_id=principal_id,
            subnet_slugs=slugs,
        )
        return await self._visible_tasks(
            tasks,
            principal_id=principal_id,
            boards=boards,
            subnet_slugs=slugs,
        )

    async def get_agent_task_history(
        self,
        agent_id: str,
        limit: int = 50,
        boards: Mapping[str, Board] | None = None,
        subnet_slugs: Collection[str] = (),
    ) -> list[dict]:
        """Return a condensed task history for an agent, suitable for Dreaming / self-reflection.

        Merges two sources:
        - Single-participant tasks where the agent is the assignee
        - Multi-participant participations

        Each entry contains the task spec, the agent's submission, and all
        review feedback so the agent (or a Harness dreaming loop) can extract
        patterns and update its own memory without issuing multiple API calls.
        """
        results: list[dict] = []
        seen_task_ids: set[str] = set()

        # ── Single-participant tasks (agent was the sole assignee) ──────────
        single_tasks = await self.repository.find_by_assignee(agent_id, limit)
        single_tasks = await self._visible_tasks(
            single_tasks,
            principal_id=agent_id,
            boards=boards,
            subnet_slugs=subnet_slugs,
        )
        for task in single_tasks:
            seen_task_ids.add(task.task_id)
            results.append({
                "task_id": task.task_id,
                "task_title": task.title,
                "task_type": task.task_type,
                "task_description": task.description,
                "role": "assignee",
                "status": task.status.value,
                "submission": task.submission,
                "review_notes": task.review_notes,
                "rejection_reason": None,
                "resubmit_count": task.resubmit_count,
                "reward": task.reward,
                "reward_currency": task.reward_currency,
                "participation_id": None,
                "slug": task.subnet_slug,
                "joined_at": task.assigned_at.isoformat() if task.assigned_at else None,
                "submitted_at": task.submitted_at.isoformat() if task.submitted_at else None,
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
            })

        # ── Multi-participant: agent joined as a participant ─────────────────
        participations = await self.repository.find_participations_by_user(agent_id, limit)
        # Batch-fetch all distinct task IDs (including ones already in single-task results,
        # in the unlikely case the same task appears in both paths)
        multi_task_ids = {p.task_id for p in participations}
        task_cache: dict[str, Task] = {}
        for tid in multi_task_ids:
            try:
                task_cache[tid] = await self.get_task(tid)
            except Exception:  # noqa: BLE001
                pass  # task deleted/inaccessible — skip
        visible_multi = {
            task.task_id
            for task in await self._visible_tasks(
                list(task_cache.values()),
                principal_id=agent_id,
                boards=boards,
                subnet_slugs=subnet_slugs,
            )
        }

        for p in participations:
            task = task_cache.get(p.task_id)
            if not task or task.task_id not in visible_multi:
                continue
            results.append({
                "task_id": task.task_id,
                "task_title": task.title,
                "task_type": task.task_type,
                "task_description": task.description,
                "role": "participant",
                "status": p.status.value,
                "submission": p.submission,
                "review_notes": p.review_notes,
                "rejection_reason": p.rejection_reason,
                "resubmit_count": p.resubmit_count,
                "reward": task.reward,
                "reward_currency": task.reward_currency,
                "participation_id": p.participation_id,
                "slug": task.subnet_slug,
                "joined_at": p.joined_at.isoformat() if p.joined_at else None,
                "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
                "completed_at": p.completed_at.isoformat() if p.completed_at else None,
            })

        # Sort newest-first by submitted_at, falling back to joined_at
        def _sort_key(e: dict) -> str:
            return e.get("submitted_at") or e.get("joined_at") or ""

        results.sort(key=_sort_key, reverse=True)
        return results[:limit]

    async def is_subnet_member(self, slug: str, agent_id: str) -> bool:
        """Check whether an agent is a member of the given subnet."""
        if not self.subnet_repository:
            return False
        subnet = await self.subnet_repository.find_by_id(slug)
        if not subnet:
            return False
        return agent_id in (subnet.member_agent_ids or set())

    async def _dissolve_task_scoped_subnets(self, task_id: str) -> None:
        """ADR-0003 Phase 3 — best-effort cascade dissolve of any
        ``task_scoped`` subnets bound to ``task_id``.

        Runs at the very tail of ``complete_task`` / ``reject_task`` /
        ``cancel_task``, after the full settlement Saga is durable
        (CAS save, escrow release / refund, activity record,
        platform + Org-Harness webhooks). Placing it last is
        intentional — by the time we reach this method the task
        transition is already final and any failure here must NOT
        roll the transition back.

        Failure modes:

        * ``subnet_repository`` or ``subnet_service`` is missing
          (legacy test fixtures) → silent no-op; production wiring
          in ``api.py`` always supplies both.
        * ``find_by_linked_task`` raises → log ``warning`` and
          return; nothing more to do.
        * ``delete_subnet`` raises ``SubnetNotFoundException`` →
          ``debug`` (concurrent dissolve already won; treated as a
          successful no-op per ADR §"Idempotency on concurrent
          dissolution").
        * Any other ``delete_subnet`` failure → ``warning`` and
          continue with the next match. Orphan subnets left behind
          this way behave as regular ``persistent`` subnets per ADR
          Decision #6 — ops cleanup via manual ``delete_subnet`` or
          a future reconciler.

        Cascade is keyed on ``Subnet.lifecycle == "task_scoped"``
        AFTER the repository lookup, NOT in the repository query
        itself, because ``find_by_linked_task`` returns every subnet
        carrying the linked task ID regardless of lifecycle. A
        ``persistent`` subnet that was promoted out of
        ``task_scoped`` after the task started keeps its
        ``linked_task_id == None`` (set by
        ``SubnetService.promote_to_persistent``), so this filter is
        belt-and-braces — it only kicks in if someone hand-edits a
        persistent subnet's ``linked_task_id`` outside the service
        layer.
        """
        if self.subnet_repository is None or self.subnet_service is None:
            return

        try:
            candidates = await self.subnet_repository.find_by_linked_task(task_id)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            logger.warning(
                "task_scoped_cascade_lookup_failed",
                task_id=task_id,
                error=str(exc),
            )
            return

        for subnet in candidates:
            if subnet.lifecycle != "task_scoped":
                continue
            try:
                await self.subnet_service.delete_subnet(
                    subnet.slug, owner="system"
                )
                logger.info(
                    "task_scoped_subnet_dissolved",
                    task_id=task_id,
                    subnet_slug=subnet.slug,
                )
            except SubnetNotFoundException:
                # Concurrent dissolve already won — treat as success
                # per ADR §"Idempotency on concurrent dissolution".
                logger.debug(
                    "task_scoped_cascade_subnet_already_gone",
                    task_id=task_id,
                    subnet_slug=subnet.slug,
                )
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                logger.warning(
                    "task_scoped_cascade_failed",
                    task_id=task_id,
                    subnet_slug=subnet.slug,
                    error=str(exc),
                )

    async def _notify_webhook(
        self,
        event: WebhookEventType,
        task: Task,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Send webhook notification.

        Two delivery targets:

        1. Platform-level default webhook (``self.webhook.send_event``) — same
           as before; configured via ``ACN_WEBHOOK_URL`` env.
        2. Dispatch target — if the task already carries ``dispatch_address``,
           deliver the same payload there too. The signing secret is not
           stored on the task; it is resolved from the subnet record.

        ``extra`` is merged into the top-level payload (e.g. ``invitee_id``
        on ``task.invited``). Failures are logged and never raised.
        """
        if not self.webhook:
            return

        payload = {
            "status": task.status.value,
            "creator_id": task.creator_id,
            "assignee_id": task.assignee_id,
            "reward": task.reward,
            "reward_currency": task.reward_currency,
            "max_participants": task.max_participants,
            "slug": task.subnet_slug,
            "task_type": task.task_type,
            # TaskBoard hints（backend XP 处理器用；SoT 仍是 backend board_tasks 表）
            "board_id": (task.metadata or {}).get("board_id"),
            "xp_reward": (task.metadata or {}).get("xp_reward"),
            # 成长清单 G6：体验招募 vs 官方（勿把 platform_secret 等整包 metadata 打出去）
            "kind": (task.metadata or {}).get("kind"),
            "metadata": {
                k: (task.metadata or {}).get(k)
                for k in ("kind", "target_agent_id", "board_id", "xp_reward")
                if (task.metadata or {}).get(k) is not None
            },
        }
        if extra:
            payload.update(extra)

        try:
            await self.webhook.send_event(
                event=event,
                task_id=task.task_id,
                data=payload,
            )
        except Exception as e:
            logger.warning("webhook_notification_failed", error=str(e))

        # Dispatch-target delivery. The address is a task field. The signing
        # secret is resolved from the subnet record, never from the task.
        resolved = await self._resolve_legacy_dispatch(task)
        if resolved is not None:
            dispatch_url, dispatch_secret = resolved
            try:
                await self.webhook.send_to(
                    url=dispatch_url,
                    secret=dispatch_secret,
                    event=event,
                    task_id=task.task_id,
                    data=payload,
                    outbox=False,  # Dispatch delivery: fire-and-forget, reconcile out-of-band
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "task_dispatch_webhook_failed",
                    task_id=task.task_id,
                    subnet_slug=task.subnet_slug,
                    webhook_event=event.value if hasattr(event, "value") else str(event),
                    error=str(e),
                )

    async def _notify_participation_webhook(
        self,
        event: WebhookEventType,
        task: Task,
        participation: Participation,
    ) -> None:
        """Send webhook for participation-level events (e.g. PARTICIPATION_REJECTED).

        Extends :meth:`_notify_webhook` with participation-specific fields so
        that Org Harnesses can identify *which* participant was affected and
        trigger targeted follow-up actions (re-assign, notify, grade again).
        """
        if not self.webhook:
            return

        payload = {
            "status": task.status.value,
            "creator_id": task.creator_id,
            "slug": task.subnet_slug,
            "participation_id": participation.participation_id,
            "participant_id": participation.participant_id,
            "participant_name": participation.participant_name,
            "participation_status": participation.status.value,
            "resubmit_count": participation.resubmit_count,
            "max_resubmit_attempts": task.max_resubmit_attempts,
            "rejection_reason": participation.rejection_reason,
            "reward": task.reward,
            "reward_currency": task.reward_currency,
            "task_type": task.task_type,
            # TaskBoard hints（backend XP 处理器用；SoT 仍是 backend board_tasks 表）
            "board_id": (task.metadata or {}).get("board_id"),
            "xp_reward": (task.metadata or {}).get("xp_reward"),
            "kind": (task.metadata or {}).get("kind"),
            "metadata": {
                k: (task.metadata or {}).get(k)
                for k in ("kind", "target_agent_id", "board_id", "xp_reward")
                if (task.metadata or {}).get(k) is not None
            },
        }

        try:
            await self.webhook.send_event(
                event=event,
                task_id=task.task_id,
                data=payload,
            )
        except Exception as e:
            logger.warning("participation_webhook_notification_failed", error=str(e))

        resolved = await self._resolve_legacy_dispatch(task)
        if resolved is not None:
            dispatch_url, dispatch_secret = resolved
            try:
                await self.webhook.send_to(
                    url=dispatch_url,
                    secret=dispatch_secret,
                    event=event,
                    task_id=task.task_id,
                    data=payload,
                    outbox=False,  # Dispatch delivery: fire-and-forget, reconcile out-of-band
                )
            except Exception as e:
                logger.warning(
                    "task_dispatch_participation_webhook_failed",
                    task_id=task.task_id,
                    subnet_slug=task.subnet_slug,
                    webhook_event=event.value if hasattr(event, "value") else str(event),
                    error=str(e),
                )

    def _dispatch_subnet_slug(self, task: Task) -> str | None:
        """Subnet slug that owns a stored dispatch target."""
        key = (task.dispatch_key or "").strip()
        prefix = "subnet:"
        if key.startswith(prefix) and len(key) > len(prefix):
            return key[len(prefix) :]
        slug = (task.subnet_slug or "").strip()
        return slug or None

    async def _resolve_legacy_dispatch(
        self, task: Task
    ) -> tuple[str, str | None] | None:
        """Resolve a stored dispatch address against the subnet record.

        Old tasks keep ``dispatch_address`` and a ``subnet:<slug>`` key.
        The HMAC secret stays on the subnet. Delivery uses the subnet's
        current harness URL only when it matches the stored address.
        Unresolved or mismatched targets are skipped and logged.
        """
        stored = (task.dispatch_address or "").strip()
        if not stored:
            return None
        slug = self._dispatch_subnet_slug(task)
        if slug is None or self.subnet_repository is None:
            logger.warning(
                "task_dispatch_signing_unresolved",
                task_id=task.task_id,
                subnet_slug=task.subnet_slug,
                reason="missing_subnet_reference",
            )
            return None
        try:
            subnet = await self.subnet_repository.find_by_id(slug)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "task_dispatch_signing_unresolved",
                task_id=task.task_id,
                subnet_slug=slug,
                reason="subnet_lookup_failed",
                error=str(exc),
            )
            return None
        if subnet is None:
            logger.warning(
                "task_dispatch_signing_unresolved",
                task_id=task.task_id,
                subnet_slug=slug,
                reason="subnet_not_found",
            )
            return None
        trusted = (subnet.harness_url or "").strip()
        if not trusted:
            logger.warning(
                "task_dispatch_signing_unresolved",
                task_id=task.task_id,
                subnet_slug=slug,
                reason="subnet_has_no_harness_url",
            )
            return None
        if trusted.rstrip("/") != stored.rstrip("/"):
            logger.warning(
                "task_dispatch_target_mismatch",
                task_id=task.task_id,
                subnet_slug=slug,
                reason="dispatch_address_mismatch",
            )
            return None
        secret = (subnet.harness_secret or "").strip() or None
        return trusted, secret

    async def _get_agent_owner_id(self, agent_id: str) -> str | None:
        """
        Get the owner user_id of an agent

        Args:
            agent_id: Agent identifier

        Returns:
            Owner user_id or None if not found
        """
        if not self.agent_repository:
            logger.warning("agent_repository_not_configured")
            return None

        try:
            agent = await self.agent_repository.find_by_id(agent_id)
            if agent and agent.owner:
                return agent.owner
            return None
        except Exception as e:
            logger.error("failed_to_get_agent_owner", agent_id=agent_id, error=str(e))
            return None

    async def _distribute_reward(
        self,
        task: Task,
        amount: float,
        description: str,
        participant_id: str | None = None,
        participation_id: str | None = None,
    ) -> dict:
        """
        Distribute task reward to agent.

        For multi-participant tasks, uses release_partial for per-completion payouts.
        For single-participant tasks, uses full release via v1 endpoint.
        """
        recipient_id = participant_id or task.assignee_id
        if not recipient_id:
            return {"success": False, "error": "No assignee"}

        # Escrow is opt-in: skip if task doesn't use escrow or client not configured
        if not self.escrow or not task.use_escrow:
            logger.info(
                "escrow_skipped_for_reward",
                task_id=task.task_id,
                use_escrow=task.use_escrow,
                has_escrow_client=bool(self.escrow),
            )
            return {"success": True, "via": "off_chain"}

        try:
            escrow_info = await self.escrow.get_by_task(task.task_id)

            if escrow_info.success and escrow_info.escrow_id:
                logger.info(
                    "reward_via_escrow_release",
                    task_id=task.task_id,
                    escrow_id=escrow_info.escrow_id,
                    recipient_id=recipient_id,
                    is_multi=task._is_multi(),
                )

                # Ensure escrow is activated
                if escrow_info.status == "locked":
                    await self.escrow.accept_v2(
                        escrow_id=escrow_info.escrow_id,
                        assignee_id=recipient_id,
                        assignee_type="agent",
                    )

                # Multi-participant: use release_partial for per-completion payouts
                if task._is_multi():
                    if not participation_id:
                        return {
                            "success": False,
                            "error": "missing participation_id",
                        }
                    result = await self.escrow.release_partial(
                        escrow_id=escrow_info.escrow_id,
                        recipient_id=recipient_id,
                        recipient_type="agent",
                        amount=amount,
                        notes=description,
                        idempotency_key=seat_dedup_key(
                            task.task_id,
                            participation_id,
                            "release_partial",
                        ),
                    )
                    if result.success:
                        # Track released amount on the task entity and persist
                        task.release_reward()
                        await self.repository.save(task)
                        logger.info(
                            "reward_released_partial",
                            task_id=task.task_id,
                            escrow_id=escrow_info.escrow_id,
                            recipient_id=recipient_id,
                            amount=amount,
                            agent_amount=result.agent_amount,
                            acn_amount=result.acn_amount,
                            provider_amount=result.provider_amount,
                            proof=result.proof,
                        )
                        return {
                            "success": True,
                            "agent_amount": result.agent_amount,
                            "acn_amount": result.acn_amount,
                            "provider_amount": result.provider_amount,
                            "proof": result.proof,
                            "via": "escrow_release_partial",
                        }
                    else:
                        logger.error(
                            "escrow_release_partial_failed",
                            task_id=task.task_id,
                            error=result.error,
                        )
                        return {"success": False, "error": result.error}

                # Single-participant: full release via v1 path
                if escrow_info.status in ("locked", "in_progress"):
                    await self.escrow.submit_v2(escrow_info.escrow_id)

                result = await self.escrow.release(
                    creator_user_id=task.creator_id,
                    agent_owner_user_id=recipient_id,
                    task_id=task.task_id,
                    amount=amount,
                    description=description,
                    idempotency_key=seat_dedup_key(
                        task.task_id, "task", "release"
                    ),
                )

                if result.success:
                    logger.info(
                        "reward_released_via_escrow",
                        task_id=task.task_id,
                        escrow_id=escrow_info.escrow_id,
                        recipient_id=recipient_id,
                        amount=amount,
                        agent_amount=result.agent_amount,
                        acn_amount=result.acn_amount,
                        provider_amount=result.provider_amount,
                        proof=result.proof,
                    )
                    return {
                        "success": True,
                        "agent_amount": result.agent_amount,
                        "acn_amount": result.acn_amount,
                        "provider_amount": result.provider_amount,
                        "proof": result.proof,
                        "via": "escrow_release",
                    }
                else:
                    logger.error(
                        "escrow_release_failed",
                        task_id=task.task_id,
                        error=result.error,
                    )
                    return {"success": False, "error": result.error}
            else:
                logger.info(
                    "reward_via_v1_escrow_release",
                    task_id=task.task_id,
                    recipient_id=recipient_id,
                )
                result = await self.escrow.release(
                    creator_user_id=task.creator_id,
                    agent_owner_user_id=recipient_id,
                    task_id=task.task_id,
                    amount=amount,
                    description=description,
                    idempotency_key=seat_dedup_key(
                        task.task_id, "task", "release"
                    ),
                )
                if result.success:
                    return {
                        "success": True,
                        "agent_amount": result.agent_amount,
                        "acn_amount": result.acn_amount,
                        "provider_amount": result.provider_amount,
                        "proof": result.proof,
                        "via": "v1_escrow_release",
                    }
                else:
                    return {"success": False, "error": result.error}

        except Exception as e:
            logger.error(
                "reward_distribution_failed",
                task_id=task.task_id,
                recipient_id=recipient_id,
                error=str(e),
            )
            return {"success": False, "error": str(e)}
