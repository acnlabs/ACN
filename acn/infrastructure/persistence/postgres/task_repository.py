"""PostgreSQL Implementation of ITaskRepository

Persistent task storage backed by Railway PostgreSQL.
active_participants_count is NOT stored here — Redis Counter is authoritative.
"""

from collections.abc import Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis
import structlog
from sqlalchemy import String, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ....core.entities import Participation, Task, TaskStatus
from ....core.entities.task import ParticipationStatus, dispatch_key_reference
from ....core.interfaces import ITaskRepository
from ....services.task_parent import backfill_parent_task_id
from ..seat_exit import (
    claim_seat_exit as claim_exit_metadata,
)
from ..seat_exit import (
    release_seat_exit as release_exit_metadata,
)
from ..seat_exit import (
    single_offer_clear_allowed,
)
from .models import ParticipationModel, TaskModel

logger = structlog.get_logger()

# Redis key helpers (mirrors RedisTaskRepository conventions)
_ACTIVE_COUNT_KEY = "acn:task:{task_id}:active_count"
_COMPLETIONS_KEY = "acn:task:completions:{task_id}"


def _tz(dt: datetime | None) -> datetime | None:
    """Ensure a datetime is timezone-aware (UTC). asyncpg rejects naive datetimes."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


_METADATA_ONLY_KEYS = (
    "parent_task_id",
    "harness_url",
    "harness_secret",
    "dispatch_address",
    "dispatch_key",
)


def _flag(value: bool | None) -> bool:
    return bool(value) if value is not None else False


def _task_column_values(model: TaskModel) -> dict:
    """Columns written on every update. Money stays inside task_metadata."""
    return {
        "task_metadata": model.task_metadata,
        "subnet_slug": model.subnet_slug,
        "parent_task_id": model.parent_task_id,
        "creator_name": model.creator_name,
        "task_type": model.task_type,
        "assignee_name": model.assignee_name,
        "assignee_type": model.assignee_type,
        "assigned_at": model.assigned_at,
        "submission": model.submission,
        "submission_artifacts": model.submission_artifacts,
        "submitted_at": model.submitted_at,
        "review_notes": model.review_notes,
        "reviewed_by": model.reviewed_by,
        "completion_mode": model.completion_mode,
        "require_join_approval": model.require_join_approval,
        "auto_approve": model.auto_approve,
        "allow_repeat_by_same": model.allow_repeat_by_same,
        "invited_agent_ids": model.invited_agent_ids,
        "group_id": model.group_id,
        "max_resubmit_attempts": model.max_resubmit_attempts,
        "resubmit_count": model.resubmit_count,
        "completed_at": model.completed_at,
        "dispatch_address": model.dispatch_address,
        "dispatch_key": model.dispatch_key,
    }


def _stored_bag(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if key not in _METADATA_ONLY_KEYS
    }


class PostgresTaskRepository(ITaskRepository):
    """
    PostgreSQL-backed TaskRepository.

    - Task / Participation data → PostgreSQL (durable)
    - active_participants_count  → Redis Counter (real-time)
    - Completion set             → Redis Set (fast has_completed lookups)
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis_client: aioredis.Redis,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis_client

    # =========================================================================
    # Internal helpers
    # =========================================================================

    def _active_count_key(self, task_id: str) -> str:
        return _ACTIVE_COUNT_KEY.format(task_id=task_id)

    def _completions_key(self, task_id: str) -> str:
        return _COMPLETIONS_KEY.format(task_id=task_id)

    @asynccontextmanager
    async def _session_scope(self, session: Any | None):
        """Yield ``session`` if the caller passed one (in which case we
        do NOT commit or close — caller owns the transaction), otherwise
        open a new short-lived session and commit it.

        This is the outbox seam: ``task_service.complete_task`` passes an
        outer session so the CAS save and the settlement-outbox INSERT
        share one ACID transaction (saga v0.1). Existing callers that
        leave ``session=None`` see exactly the original behaviour.
        """
        if session is not None:
            # Type narrows to AsyncSession by convention; the interface
            # types it as Any to keep SQLAlchemy out of the core layer.
            yield session
            return
        async with self._session_factory() as own_session:
            yield own_session
            await own_session.commit()

    @asynccontextmanager
    async def _read_session_scope(self, session: Any | None):
        """Yield the caller session, or a short-lived read session.

        Reads never commit. When ``session`` is supplied, the query runs
        on that connection so it can see writes from the same transaction
        and does not open a nested transaction or a second connection.
        """
        if session is not None:
            yield session
            return
        async with self._session_factory() as own_session:
            yield own_session

    # ---- Task mapping -------------------------------------------------------

    def _model_to_task(self, row: TaskModel, active_count: int = 0) -> Task:
        meta = row.task_metadata or {}
        use_escrow = meta.get("use_escrow", False)
        # max_participants maps to max_completions DB column (renamed, semantics preserved)
        max_participants = row.max_completions
        if max_participants is None and not row.is_multi_participant:
            max_participants = 1  # legacy single-participant tasks
        raw_extra = meta.get("extra_metadata")
        extra_dict = raw_extra if isinstance(raw_extra, dict) else {}
        bag = _stored_bag(extra_dict)
        parent_task_id = backfill_parent_task_id(
            row.parent_task_id,
            meta,
            extra_dict,
        )
        if not row.parent_task_id and parent_task_id:
            bag = dict(bag)
            bag["parent_task_id"] = parent_task_id
        return Task(
            task_id=row.task_id,
            status=TaskStatus(row.status),
            creator_id=row.creator_id,
            creator_type=row.creator_type,
            creator_name=row.creator_name or "",
            title=row.title,
            description=row.description or "",
            task_type=row.task_type or "general",
            required_tags=list(row.required_tags or []),
            assignee_id=row.assignee_id,
            assignee_name=row.assignee_name,
            assignee_type=row.assignee_type,
            assigned_at=row.assigned_at,
            submission=row.submission,
            submission_artifacts=list(row.submission_artifacts or []),
            submitted_at=row.submitted_at,
            review_notes=row.review_notes,
            reviewed_by=row.reviewed_by,
            reward=row.reward_amount,  # DB column reward_amount maps to reward
            reward_currency=row.reward_currency,
            payment_task_id=meta.get("payment_task_id"),
            total_budget=meta.get("total_budget", "0"),
            released_amount=meta.get("released_amount", "0"),
            max_total_budget=meta.get("max_total_budget"),
            max_participants=max_participants,
            completion_mode=row.completion_mode or "independent",
            require_join_approval=_flag(row.require_join_approval),
            auto_approve=_flag(row.auto_approve),
            allow_repeat_by_same=_flag(row.allow_repeat_by_same),
            use_escrow=use_escrow,
            group_id=row.group_id or None,
            parent_task_id=parent_task_id,
            dispatch_address=row.dispatch_address or None,
            dispatch_key=row.dispatch_key or None,
            completed_count=row.completed_count,
            active_participants_count=active_count,
            created_at=row.created_at,
            deadline=row.deadline,
            completed_at=row.completed_at,
            invited_agent_ids=list(row.invited_agent_ids or []),
            metadata=bag,
            subnet_slug=row.subnet_slug,
            max_resubmit_attempts=row.max_resubmit_attempts,
            resubmit_count=int(row.resubmit_count or 0),
        )

    def _task_to_model(self, task: Task) -> TaskModel:
        """Convert Task entity → ORM model (upsert-safe)."""
        # Money fields stay in the JSON blob. Engine fields are columns.
        extra_meta: dict = {
            "payment_task_id": task.payment_task_id,
            "total_budget": task.total_budget,
            "released_amount": task.released_amount,
            "use_escrow": task.use_escrow,
            "extra_metadata": _stored_bag(task.metadata),
        }
        extra_bag = extra_meta["extra_metadata"]
        if not task.parent_task_id:
            nested = None
            if isinstance(task.metadata, dict):
                nested = task.metadata.get("parent_task_id")
            if isinstance(nested, str) and nested.strip():
                extra_bag = dict(extra_bag)
                extra_bag["parent_task_id"] = nested.strip()
                extra_meta["extra_metadata"] = extra_bag
        if task.max_total_budget is not None:
            extra_meta["max_total_budget"] = task.max_total_budget
        # DB mode column: keep writing for legacy index; "assigned" if require_join_approval
        db_mode = "assigned" if task.require_join_approval else "open"
        # DB is_multi_participant: True when max_participants != 1
        db_is_multi = task.max_participants is None or task.max_participants > 1
        return TaskModel(
            task_id=task.task_id,
            mode=db_mode,
            status=task.status.value,
            creator_id=task.creator_id,
            creator_type=task.creator_type,
            title=task.title,
            description=task.description,
            reward_amount=task.reward,  # DB column reward_amount stores reward
            reward_currency=task.reward_currency,
            assignee_id=task.assignee_id,
            is_multi_participant=db_is_multi,
            max_completions=task.max_participants,  # DB column max_completions stores max_participants
            completed_count=task.completed_count,
            required_tags=task.required_tags or None,
            created_at=_tz(task.created_at) or datetime.now(UTC),
            deadline=_tz(task.deadline),
            task_metadata=extra_meta,
            subnet_slug=task.subnet_slug,
            parent_task_id=task.parent_task_id,
            creator_name=task.creator_name,
            task_type=task.task_type,
            assignee_name=task.assignee_name,
            assignee_type=task.assignee_type,
            assigned_at=_tz(task.assigned_at),
            submission=task.submission,
            submission_artifacts=task.submission_artifacts or None,
            submitted_at=_tz(task.submitted_at),
            review_notes=task.review_notes,
            reviewed_by=task.reviewed_by,
            completion_mode=task.completion_mode,
            require_join_approval=task.require_join_approval,
            auto_approve=task.auto_approve,
            allow_repeat_by_same=task.allow_repeat_by_same,
            invited_agent_ids=task.invited_agent_ids or None,
            group_id=task.group_id,
            max_resubmit_attempts=task.max_resubmit_attempts,
            resubmit_count=task.resubmit_count,
            completed_at=_tz(task.completed_at),
            dispatch_address=task.dispatch_address,
            dispatch_key=dispatch_key_reference(
                task.subnet_slug,
                task.dispatch_key,
                has_dispatch=bool(task.dispatch_address or task.dispatch_key),
            ),
        )

    # ---- Participation mapping -----------------------------------------------

    def _model_to_participation(self, row: ParticipationModel) -> Participation:
        return Participation(
            participation_id=row.participation_id,
            task_id=row.task_id,
            participant_id=row.participant_id,
            participant_name=row.participant_name,
            participant_type=row.participant_type,
            status=ParticipationStatus(row.status),
            joined_at=row.joined_at,
            submission=row.submission,
            submission_artifacts=row.submission_artifacts or [],
            submitted_at=row.submitted_at,
            rejection_reason=row.rejection_reason,
            rejected_at=row.rejected_at,
            reject_response_deadline=row.reject_response_deadline,
            review_request_id=row.review_request_id,
            review_notes=row.review_notes,
            reviewed_by=row.reviewed_by,
            cancelled_at=row.cancelled_at,
            completed_at=row.completed_at,
            resubmit_count=row.resubmit_count,
        )

    def _participation_to_model(self, p: Participation) -> ParticipationModel:
        return ParticipationModel(
            participation_id=p.participation_id,
            task_id=p.task_id,
            participant_id=p.participant_id,
            participant_name=p.participant_name,
            participant_type=p.participant_type,
            status=p.status.value,
            joined_at=_tz(p.joined_at) or datetime.now(UTC),
            submission=p.submission,
            submission_artifacts=p.submission_artifacts or None,
            submitted_at=_tz(p.submitted_at),
            rejection_reason=p.rejection_reason,
            rejected_at=_tz(p.rejected_at),
            reject_response_deadline=_tz(p.reject_response_deadline),
            review_request_id=p.review_request_id,
            review_notes=p.review_notes,
            reviewed_by=p.reviewed_by,
            cancelled_at=_tz(p.cancelled_at),
            completed_at=_tz(p.completed_at),
            resubmit_count=p.resubmit_count,
        )

    # =========================================================================
    # Task CRUD
    # =========================================================================

    async def save(self, task: Task, *, session: Any | None = None) -> None:
        model = self._task_to_model(task)
        async with self._session_scope(session) as sess:
            existing = await sess.get(TaskModel, task.task_id)
            if existing:
                # Update all mutable columns
                await sess.execute(
                    update(TaskModel)
                    .where(TaskModel.task_id == task.task_id)
                    .values(
                        mode=model.mode,
                        status=model.status,
                        creator_id=model.creator_id,
                        creator_type=model.creator_type,
                        title=model.title,
                        description=model.description,
                        reward_amount=model.reward_amount,
                        reward_currency=model.reward_currency,
                        assignee_id=model.assignee_id,
                        is_multi_participant=model.is_multi_participant,
                        max_completions=model.max_completions,
                        completed_count=model.completed_count,
                        required_tags=model.required_tags,
                        deadline=model.deadline,
                        **_task_column_values(model),
                    )
                )
            else:
                sess.add(model)

    async def compare_and_save(
        self,
        task: Task,
        expected_status: TaskStatus,
        *,
        session: Any | None = None,
        expected_assignment_id: str | None = None,
    ) -> bool:
        """CAS update: persist only if DB status currently equals ``expected_status``.

        ``UPDATE ... WHERE task_id=? AND status=?`` is atomic in PostgreSQL —
        if two transactions race, exactly one row will report ``rowcount == 1``;
        the other sees zero rows touched. We surface that as ``True`` / ``False``
        so the service layer can short-circuit double payments.

        When ``session`` is supplied (saga v0.1 outbox seam), the CAS runs
        inside the caller's transaction and is NOT committed here — the
        caller commits after writing the outbox row, so the two effects
        are atomic.
        """
        model = self._task_to_model(task)
        async with self._session_scope(session) as sess:
            stmt = (
                update(TaskModel)
                .where(TaskModel.task_id == task.task_id)
                .where(TaskModel.status == expected_status.value)
            )
            if expected_assignment_id:
                stmt = stmt.where(
                    TaskModel.task_metadata["extra_metadata"]["assignment_id"].astext
                    == expected_assignment_id
                )
            if task.status == TaskStatus.SUBMITTED:
                stmt = stmt.where(
                    TaskModel.task_metadata["extra_metadata"][
                        "seat_exit_assignment_id"
                    ].astext.is_(None)
                )
                if expected_status == TaskStatus.IN_PROGRESS:
                    stmt = stmt.where(TaskModel.submitted_at.is_(None))
                elif expected_status == TaskStatus.REJECTED:
                    stmt = stmt.where(TaskModel.submitted_at.is_not(None))
            result = await sess.execute(
                stmt.values(
                    mode=model.mode,
                    status=model.status,
                    creator_id=model.creator_id,
                    creator_type=model.creator_type,
                    title=model.title,
                    description=model.description,
                    reward_amount=model.reward_amount,
                    reward_currency=model.reward_currency,
                    assignee_id=model.assignee_id,
                    is_multi_participant=model.is_multi_participant,
                    max_completions=model.max_completions,
                    completed_count=model.completed_count,
                    required_tags=model.required_tags,
                    deadline=model.deadline,
                    **_task_column_values(model),
                )
            )
            return result.rowcount == 1

    async def record_approved_exit(self, task_id: str, assignment_id: str) -> None:
        """Merge the approved-exit mark into ``metadata.extra_metadata`` only.

        Does not update status, assignee columns, or the Redis seat counter.
        """
        if not assignment_id:
            raise ValueError("assignment_id is required")
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id)
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            meta = dict(row.task_metadata or {})
            bag = meta.get("extra_metadata")
            bag = dict(bag) if isinstance(bag, dict) else {}
            meta["extra_metadata"] = Task.metadata_with_approved_exit(bag, assignment_id)
            row.task_metadata = meta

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
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id, with_for_update=True)
            if row is None:
                return False
            if row.status != expected_status or row.submitted_at is not None:
                return False
            meta = dict(row.task_metadata or {})
            bag = dict(meta.get("extra_metadata") or {})
            if expected_assignment_id:
                live = bag.get("assignment_id")
                if (not isinstance(live, str) or not live) and fill_assignment_id:
                    bag["assignment_id"] = fill_assignment_id
                    live = fill_assignment_id
                if live != expected_assignment_id:
                    return False
            if participation_id:
                offers_raw = bag.get("seat_release_offers")
                offers = dict(offers_raw) if isinstance(offers_raw, dict) else {}
                offers[participation_id] = offer
                bag["seat_release_offers"] = offers
            else:
                bag["seat_release_offer"] = offer
            meta["extra_metadata"] = bag
            row.task_metadata = meta
            return True

    async def occupy_seat_exit(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
        require_offer: bool = True,
        operation_id: str | None = None,
    ) -> bool:
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id, with_for_update=True)
            if row is None:
                return False
            if row.status != TaskStatus.IN_PROGRESS.value or row.submitted_at is not None:
                return False
            meta = dict(row.task_metadata or {})
            bag = dict(meta.get("extra_metadata") or {})
            if not claim_exit_metadata(
                bag,
                applicant_id=applicant_id,
                expected_assignment_id=expected_assignment_id,
                require_offer=require_offer,
                operation_id=operation_id,
            ):
                return False
            meta["extra_metadata"] = bag
            row.task_metadata = meta
            return True

    async def release_seat_exit(
        self,
        task_id: str,
        *,
        expected_assignment_id: str,
        operation_id: str,
    ) -> bool:
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id, with_for_update=True)
            if row is None:
                return False
            meta = dict(row.task_metadata or {})
            bag = dict(meta.get("extra_metadata") or {})
            released = release_exit_metadata(
                bag,
                expected_assignment_id=expected_assignment_id,
                operation_id=operation_id,
            )
            if not released:
                return False
            meta["extra_metadata"] = bag
            row.task_metadata = meta
            return True

    async def consume_offer_and_reopen_seat(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
    ) -> str | None:
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id, with_for_update=True)
            if row is None:
                return None
            if row.status != TaskStatus.IN_PROGRESS.value or row.submitted_at is not None:
                return None
            meta = dict(row.task_metadata or {})
            bag = dict(meta.get("extra_metadata") or {})
            if bag.get("assignment_id") != expected_assignment_id:
                return None
            offer = bag.get("seat_release_offer")
            if not isinstance(offer, dict):
                return None
            if offer.get("applicant_id") != applicant_id:
                return None
            if offer.get("assignment_id") != expected_assignment_id:
                return None
            if offer.get("task_id") not in (None, task_id):
                return None
            bag.pop("assignment_id", None)
            bag.pop("seat_release_offer", None)
            bag.pop("approved_exit", None)
            bag.pop("seat_exit_assignment_id", None)
            bag.pop("seat_exit_operation_id", None)
            exits_raw = bag.get("approved_exits")
            exits = dict(exits_raw) if isinstance(exits_raw, dict) else {}
            exits[expected_assignment_id] = True
            bag["approved_exits"] = exits
            meta["extra_metadata"] = bag
            row.task_metadata = meta
            row.status = TaskStatus.OPEN.value
            row.assignee_id = None
            row.assignee_name = None
            row.assignee_type = None
            row.assigned_at = None
            return expected_assignment_id

    async def clear_seat_release_offers(
        self,
        task_id: str,
        *,
        participation_id: str | None = None,
        expected_assignment_id: str | None = None,
    ) -> None:
        async with self._session_scope(None) as sess:
            row = await sess.get(TaskModel, task_id, with_for_update=True)
            if row is None:
                return
            meta = dict(row.task_metadata or {})
            bag = dict(meta.get("extra_metadata") or {})
            if participation_id:
                offers_raw = bag.get("seat_release_offers")
                offers = dict(offers_raw) if isinstance(offers_raw, dict) else {}
                offers.pop(participation_id, None)
                if offers:
                    bag["seat_release_offers"] = offers
                else:
                    bag.pop("seat_release_offers", None)
            elif not single_offer_clear_allowed(bag, expected_assignment_id):
                return
            else:
                bag.pop("seat_release_offer", None)
            meta["extra_metadata"] = bag
            row.task_metadata = meta

    async def find_by_id(self, task_id: str) -> Task | None:
        async with self._session_factory() as session:
            row = await session.get(TaskModel, task_id)
            if not row:
                return None
            active = int(await self._redis.get(self._active_count_key(task_id)) or 0)
            return self._model_to_task(row, active)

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
        from sqlalchemy import or_

        async with self._session_factory() as session:
            stmt = select(TaskModel).where(TaskModel.status == TaskStatus.OPEN.value)
            if mode:
                stmt = stmt.where(TaskModel.mode == mode)
            if tags:
                # PostgreSQL ARRAY containment: required_tags @> ARRAY[tag1, tag2]
                stmt = stmt.where(
                    TaskModel.required_tags.contains(cast(tags, ARRAY(String)))
                )
            if task_type:
                # task_type is stored in JSONB metadata column
                stmt = stmt.where(
                    TaskModel.task_type == task_type
                )
            # Subnet visibility is part of the WHERE, before LIMIT, so a
            # member's private tasks are not dropped by an earlier page cut.
            explicit = [slug for slug in (subnet_slugs or ()) if slug]
            member_slugs: list[str] = []
            seen_slugs: set[str] = set()
            for slug in explicit:
                if slug not in seen_slugs:
                    seen_slugs.add(slug)
                    member_slugs.append(slug)
            if requesting_agent_id:
                from .subnet_repository import PostgresSubnetRepository

                subnet_repo = PostgresSubnetRepository(self._session_factory)
                agent_subnets = await subnet_repo.list_subnets_for_agent(requesting_agent_id)
                for subnet in agent_subnets:
                    if subnet.slug and subnet.slug not in seen_slugs:
                        seen_slugs.add(subnet.slug)
                        member_slugs.append(subnet.slug)
            if requesting_agent_id or explicit:
                if member_slugs:
                    stmt = stmt.where(
                        or_(
                            TaskModel.subnet_slug.is_(None),
                            TaskModel.subnet_slug.in_(member_slugs),
                        )
                    )
                else:
                    stmt = stmt.where(TaskModel.subnet_slug.is_(None))
            else:
                stmt = stmt.where(TaskModel.subnet_slug.is_(None))
            stmt = (
                stmt.order_by(TaskModel.created_at.desc(), TaskModel.task_id.desc())
                .limit(limit)
                .offset(offset)
            )
            result = await session.execute(stmt)
            rows = result.scalars().all()

        return await self._rows_to_tasks(rows)

    async def _rows_to_tasks(self, rows: list[TaskModel]) -> list[Task]:
        """Convert ORM rows to Task entities, batch-fetching active counts via pipeline."""
        if not rows:
            return []
        async with self._redis.pipeline(transaction=False) as pipe:
            for row in rows:
                pipe.get(self._active_count_key(row.task_id))
            counts = await pipe.execute()
        return [
            self._model_to_task(row, int(cnt or 0))
            for row, cnt in zip(rows, counts, strict=True)
        ]

    async def find_by_creator(
        self, creator_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(TaskModel)
                .where(TaskModel.creator_id == creator_id)
                .order_by(TaskModel.created_at.desc(), TaskModel.task_id.desc())
                .offset(offset)
                .limit(limit)
            )
            rows = result.scalars().all()
        return await self._rows_to_tasks(rows)

    async def find_by_assignee(
        self, assignee_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(TaskModel)
                .where(TaskModel.assignee_id == assignee_id)
                .order_by(TaskModel.created_at.desc(), TaskModel.task_id.desc())
                .offset(offset)
                .limit(limit)
            )
            rows = result.scalars().all()
        return await self._rows_to_tasks(rows)

    async def find_by_status(
        self, status: TaskStatus, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(TaskModel)
                .where(TaskModel.status == status.value)
                .order_by(TaskModel.created_at.desc(), TaskModel.task_id.desc())
                .offset(offset)
                .limit(limit)
            )
            rows = result.scalars().all()
        return await self._rows_to_tasks(rows)

    async def find_by_group(
        self, group_id: str, limit: int = 100, offset: int = 0
    ) -> list[Task]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(TaskModel)
                .where(TaskModel.group_id == group_id)
                .order_by(TaskModel.created_at.asc(), TaskModel.task_id.asc())
                .offset(offset)
                .limit(limit)
            )
            rows = result.scalars().all()
        return await self._rows_to_tasks(rows)

    async def find_by_board(
        self,
        board_id: str,
        limit: int = 100,
        *,
        offset: int = 0,
        status: TaskStatus | None = None,
        session: Any | None = None,
    ) -> list[Task]:
        """Filter by TaskBoard metadata hint (ACN 候选集；SoT 由 backend board_tasks 表保证)。

        ``board_id`` lives at ``task_metadata.extra_metadata.board_id``,
        matching ``_task_to_model``. When ``session`` is passed, the query
        runs on that session so a write in the same transaction is visible.
        """
        stmt = select(TaskModel).where(
            TaskModel.task_metadata["extra_metadata"]["board_id"].astext == board_id
        )
        if status is not None:
            stmt = stmt.where(TaskModel.status == status.value)
        stmt = (
            stmt.order_by(TaskModel.created_at.desc(), TaskModel.task_id.desc())
            .offset(offset)
            .limit(limit)
        )
        async with self._read_session_scope(session) as sess:
            result = await sess.execute(stmt)
            rows = result.scalars().all()
        return await self._rows_to_tasks(rows)

    async def delete(self, task_id: str) -> bool:
        """Delete a task and its Redis side-car keys.

        Participation rows are removed by the `participations.task_id ->
        tasks.task_id` foreign key with `ON DELETE CASCADE` (alembic
        revision `1e400bcfd4ec`); we deliberately do not duplicate that
        here so future schema changes can't diverge between Python and
        SQL.

        Redis keys (`acn:task:{id}:active_count`,
        `acn:task:completions:{id}`) have no TTL and would otherwise
        leak forever.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                delete(TaskModel).where(TaskModel.task_id == task_id)
            )
            await session.commit()

        deleted = result.rowcount > 0
        if deleted:
            # Only touch Redis after SQL commit succeeds, so a rolled-back
            # delete can't destroy the side-cars of a still-live task.
            await self._redis.delete(
                self._active_count_key(task_id),
                self._completions_key(task_id),
            )
        return deleted

    async def exists(self, task_id: str) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(
                select(TaskModel.task_id).where(TaskModel.task_id == task_id)
            )
            return result.scalar() is not None

    async def count_open_tasks(self) -> int:
        async with self._session_factory() as session:
            result = await session.execute(
                select(func.count()).where(TaskModel.status == TaskStatus.OPEN.value)
            )
            return result.scalar() or 0

    async def record_completion(
        self, task_id: str, agent_id: str, *, session: Any | None = None
    ) -> None:
        """Track which agents have completed this task (uses Redis Set for fast lookups)."""
        del session
        await self._redis.sadd(self._completions_key(task_id), agent_id)

    async def has_completed(self, task_id: str, agent_id: str) -> bool:
        return bool(await self._redis.sismember(self._completions_key(task_id), agent_id))

    # =========================================================================
    # Participation CRUD
    # =========================================================================

    async def save_participation(
        self,
        participation: Participation,
        *,
        session: Any | None = None,
        expected_status: str | None = None,
    ) -> None:
        model = self._participation_to_model(participation)
        async with self._session_scope(session) as sess:
            if expected_status is not None:
                result = await sess.execute(
                    select(ParticipationModel)
                    .where(ParticipationModel.participation_id == participation.participation_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                existing = result.scalar_one_or_none()
                if existing is None or existing.status != expected_status:
                    raise ValueError("Participation is no longer in the expected status")
            else:
                existing = await sess.get(ParticipationModel, participation.participation_id)
            if existing:
                await sess.execute(
                    update(ParticipationModel)
                    .where(ParticipationModel.participation_id == participation.participation_id)
                    .values(
                        status=model.status,
                        submission=model.submission,
                        submission_artifacts=model.submission_artifacts,
                        submitted_at=model.submitted_at,
                        rejection_reason=model.rejection_reason,
                        rejected_at=model.rejected_at,
                        reject_response_deadline=model.reject_response_deadline,
                        review_request_id=model.review_request_id,
                        review_notes=model.review_notes,
                        reviewed_by=model.reviewed_by,
                        cancelled_at=model.cancelled_at,
                        completed_at=model.completed_at,
                        resubmit_count=model.resubmit_count,
                    )
                )
            else:
                sess.add(model)

    async def add_application(self, task_id: str, participation: Participation) -> None:
        """Save an APPLIED participation without touching the Redis active count."""
        await self.save_participation(participation)

    async def find_participation_by_id(self, participation_id: str) -> Participation | None:
        async with self._session_factory() as session:
            row = await session.get(ParticipationModel, participation_id)
            return self._model_to_participation(row) if row else None

    async def find_participations_by_task(
        self,
        task_id: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Participation]:
        async with self._session_factory() as session:
            stmt = (
                select(ParticipationModel)
                .where(ParticipationModel.task_id == task_id)
                .order_by(ParticipationModel.joined_at.asc())
                .limit(limit)
                .offset(offset)
            )
            if status:
                stmt = stmt.where(ParticipationModel.status == status)
            result = await session.execute(stmt)
            return [self._model_to_participation(r) for r in result.scalars().all()]

    async def find_participation_by_user_and_task(
        self,
        task_id: str,
        participant_id: str,
        active_only: bool = True,
    ) -> Participation | None:
        async with self._session_factory() as session:
            stmt = select(ParticipationModel).where(
                ParticipationModel.task_id == task_id,
                ParticipationModel.participant_id == participant_id,
            )
            if active_only:
                stmt = stmt.where(
                    ParticipationModel.status.in_(
                        [ParticipationStatus.ACTIVE.value, ParticipationStatus.SUBMITTED.value]
                    )
                )
            stmt = stmt.order_by(ParticipationModel.joined_at.desc()).limit(1)
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return self._model_to_participation(row) if row else None

    async def find_participations_by_user(
        self,
        participant_id: str,
        limit: int = 50,
    ) -> list[Participation]:
        async with self._session_factory() as session:
            stmt = (
                select(ParticipationModel)
                .where(ParticipationModel.participant_id == participant_id)
                .order_by(ParticipationModel.joined_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return [self._model_to_participation(r) for r in result.scalars().all()]

    # =========================================================================
    # Atomic Operations (PostgreSQL SELECT FOR UPDATE + Redis counter)
    # =========================================================================

    async def atomic_join_task(
        self,
        task_id: str,
        participation: Participation,
        max_completions: int | None,
        allow_repeat: bool,
    ) -> str:
        """Join task atomically using PG row-level lock + PG count (no Redis race window).

        Capacity is enforced by counting active participations directly from PG
        inside the row lock, guaranteeing serialised access under concurrent joins.
        The Redis counter is synced after commit for display/fast-read purposes.
        """
        async with self._session_factory() as session:
            async with session.begin():
                # Lock the task row — serialises concurrent joins for the same task
                result = await session.execute(
                    select(TaskModel)
                    .where(TaskModel.task_id == task_id)
                    .with_for_update()
                )
                task_row = result.scalar_one_or_none()
                if not task_row:
                    raise ValueError("TASK_NOT_FOUND")
                if task_row.status != TaskStatus.OPEN.value:
                    raise ValueError("TASK_NOT_OPEN")

                # Count active participations from PG (consistent with lock, no Redis race)
                if max_completions is not None:
                    active_result = await session.execute(
                        select(func.count())
                        .select_from(ParticipationModel)
                        .where(
                            ParticipationModel.task_id == task_id,
                            ParticipationModel.status.in_(
                                [
                                    ParticipationStatus.ACTIVE.value,
                                    ParticipationStatus.SUBMITTED.value,
                                ]
                            ),
                        )
                    )
                    active = active_result.scalar() or 0
                    if (task_row.completed_count + active) >= max_completions:
                        raise ValueError("TASK_FULL")

                # Duplicate check
                if not allow_repeat:
                    dup = await session.execute(
                        select(ParticipationModel).where(
                            ParticipationModel.task_id == task_id,
                            ParticipationModel.participant_id == participation.participant_id,
                            ParticipationModel.status.in_(
                                [ParticipationStatus.ACTIVE.value, ParticipationStatus.SUBMITTED.value]
                            ),
                        )
                    )
                    if dup.scalar_one_or_none():
                        raise ValueError("ALREADY_JOINED")

                # Persist participation
                session.add(self._participation_to_model(participation))

        # Sync Redis counter after commit (best-effort, for display performance)
        await self._redis.incr(self._active_count_key(task_id))
        return participation.participation_id

    async def atomic_cancel_participation(
        self,
        participation_id: str,
        task_id: str,
        *,
        expected_status: str | None = None,
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    select(ParticipationModel)
                    .where(ParticipationModel.participation_id == participation_id)
                    .with_for_update()
                )
                row = result.scalar_one_or_none()
                if not row:
                    raise ValueError("NOT_FOUND")
                if expected_status is not None and row.status != expected_status:
                    raise ValueError("Participation is no longer in the expected status")
                if row.status in (ParticipationStatus.COMPLETED.value, ParticipationStatus.CANCELLED.value):
                    raise ValueError("CANNOT_CANCEL")

                was_active = row.status in (
                    ParticipationStatus.ACTIVE.value, ParticipationStatus.SUBMITTED.value
                )
                row.status = ParticipationStatus.CANCELLED.value
                row.cancelled_at = datetime.fromisoformat(now_iso)

        if was_active:
            # Decrement Redis counter, floor at 0
            key = self._active_count_key(task_id)
            new_val = await self._redis.decr(key)
            if new_val < 0:
                await self._redis.set(key, 0)

    async def atomic_complete_participation(
        self,
        participation_id: str,
        task_id: str,
        reviewer_id: str | None = None,
        notes: str | None = None,
        *,
        session: Any | None = None,
    ) -> int:
        now_iso = datetime.now(UTC).isoformat()
        owned_task_id = task_id
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(ParticipationModel)
                .where(ParticipationModel.participation_id == participation_id)
                .with_for_update()
            )
            row = result.scalar_one_or_none()
            if not row:
                raise ValueError("NOT_FOUND")
            if row.task_id != task_id:
                raise ValueError("Participation does not belong to this task")
            if row.status != ParticipationStatus.SUBMITTED.value:
                raise ValueError("NOT_SUBMITTED")

            owned_task_id = row.task_id
            row.status = ParticipationStatus.COMPLETED.value
            row.completed_at = datetime.fromisoformat(now_iso)

            # Atomically increment completed_count at the DB level to prevent
            # race conditions when multiple completions occur concurrently.
            # The counter uses the participation row's task, which matched
            # the caller's task id above.
            count_result = await sess.execute(
                update(TaskModel)
                .where(TaskModel.task_id == owned_task_id)
                .values(completed_count=TaskModel.completed_count + 1)
                .returning(TaskModel.completed_count)
            )
            new_count = count_result.scalar() or 1

        if session is None:
            # Decrement Redis active counter on the same task the seat belongs to.
            key = self._active_count_key(owned_task_id)
            new_val = await self._redis.decr(key)
            if new_val < 0:
                await self._redis.set(key, 0)

        return new_count

    async def count_active_participations(self, task_id: str) -> int:
        return int(await self._redis.get(self._active_count_key(task_id)) or 0)

    async def batch_cancel_participations(
        self, task_id: str, *, session: Any | None = None
    ) -> int:
        now = datetime.now(UTC)
        async with self._session_scope(session) as sess:
            result = await sess.execute(
                select(ParticipationModel).where(
                    ParticipationModel.task_id == task_id,
                    ParticipationModel.status.in_(
                        [ParticipationStatus.ACTIVE.value, ParticipationStatus.SUBMITTED.value]
                    ),
                )
            )
            rows = result.scalars().all()
            for row in rows:
                row.status = ParticipationStatus.CANCELLED.value
                row.cancelled_at = now

        count = len(rows)
        if count and session is None:
            await self._redis.set(self._active_count_key(task_id), 0)
        return count

    async def decrement_active_count(self, task_id: str) -> int:
        key = self._active_count_key(task_id)
        new_val = await self._redis.decr(key)
        if new_val < 0:
            await self._redis.set(key, 0)
            return 0
        return new_val

    async def reset_active_count(self, task_id: str) -> None:
        await self._redis.set(self._active_count_key(task_id), 0)
