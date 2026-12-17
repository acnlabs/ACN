"""Labs task provider.

First ``ITaskProvider``. Seat and state stay in backend ``labs_tasks``.
This class calls the existing ``/api/labs/tasks`` routes and does not open
another task store. It does not call escrow, and it does not lock, release,
or refund.

``parent_task_id`` is sent on create and read back from the task detail.
Child ids come from the detail's ``children`` list. Share amounts, share
status, and any depth cap stay on the Labs side and are not copied.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

import httpx
import structlog

from acn.core.entities.board import Board
from acn.core.entities.task_domain import filter_visible_ids
from acn.core.interfaces.task_provider import (
    ITaskProvider,
    TaskCaller,
    TaskDraft,
    TaskPage,
    TaskProviderError,
    TaskReview,
    TaskSubmission,
    TaskView,
)

logger = structlog.get_logger()

_TASKS_PATH = "/api/labs/tasks"


class LabsTaskProvider(ITaskProvider):
    """Delegates task seat and state to backend Labs."""

    def __init__(
        self,
        backend_url: str,
        timeout: float = 30.0,
        internal_token: str | None = None,
    ) -> None:
        self.backend_url = backend_url.rstrip("/")
        self.timeout = timeout
        self.internal_token = internal_token

    async def create_task(
        self,
        draft: TaskDraft,
        caller: TaskCaller,
        *,
        idempotency_key: str | None = None,
    ) -> TaskView:
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        payload = await self._request(
            "POST",
            _TASKS_PATH,
            caller,
            json_body=_create_body(draft),
            extra_headers=headers,
        )
        return _view_from_payload(payload)

    async def get_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        payload = await self._request("GET", f"{_TASKS_PATH}/{task_id}", caller)
        return _view_from_payload(payload)

    async def list_tasks(
        self,
        caller: TaskCaller,
        *,
        board_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        principal_id: str | None = None,
        boards: Mapping[str, Board] | None = None,
        subnet_slugs: Collection[str] = (),
    ) -> TaskPage:
        params: dict[str, str | int] = {"limit": limit, "offset": offset}
        if board_id:
            params["board_id"] = board_id
        payload = await self._request("GET", _TASKS_PATH, caller, params=params)
        rows = payload.get("tasks") or []
        if not isinstance(rows, list):
            raise TaskProviderError("labs task list payload is missing tasks")
        tasks = [_view_from_payload(row) for row in rows]
        tasks = _filter_views(
            tasks,
            principal_id=principal_id,
            boards=boards,
            subnet_slugs=subnet_slugs,
        )
        return TaskPage(
            tasks=tasks,
            total=len(tasks),
            has_more=bool(payload.get("has_more")),
        )

    async def join_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        payload = await self._request("POST", f"{_TASKS_PATH}/{task_id}/join", caller)
        return _view_from_payload(payload)

    async def submit_task(
        self,
        task_id: str,
        submission: TaskSubmission,
        caller: TaskCaller,
    ) -> TaskView:
        payload = await self._request(
            "POST",
            f"{_TASKS_PATH}/{task_id}/submit",
            caller,
            json_body=submission.body,
        )
        return _view_from_payload(payload)

    async def review_task(
        self,
        task_id: str,
        review: TaskReview,
        caller: TaskCaller,
    ) -> TaskView:
        body: dict[str, str | bool] = {"approved": review.approved, "notes": review.notes}
        if review.agent_id:
            body["agent_id"] = review.agent_id
        payload = await self._request(
            "POST",
            f"{_TASKS_PATH}/{task_id}/review",
            caller,
            json_body=body,
        )
        return _view_from_payload(payload)

    async def cancel_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        payload = await self._request("POST", f"{_TASKS_PATH}/{task_id}/cancel", caller)
        return _view_from_payload(payload)

    def _headers(self, caller: TaskCaller, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.internal_token:
            headers["X-Internal-Token"] = self.internal_token
        if caller.authorization:
            headers["Authorization"] = caller.authorization
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        caller: TaskCaller,
        *,
        json_body: dict | None = None,
        params: dict[str, str | int] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict:
        url = f"{self.backend_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                response = await client.request(
                    method,
                    url,
                    headers=self._headers(caller, extra_headers),
                    json=json_body,
                    params=params,
                )
        except httpx.RequestError as exc:
            logger.warning("labs_task_provider_transport_error", path=path, error=str(exc))
            raise TaskProviderError(str(exc)) from exc

        if response.status_code >= 400:
            message = _error_text(response)
            logger.warning(
                "labs_task_provider_rejected",
                path=path,
                status_code=response.status_code,
                error=message,
            )
            raise TaskProviderError(message, status_code=response.status_code)

        try:
            payload = response.json()
        except ValueError as exc:
            raise TaskProviderError("labs task payload is not json") from exc
        if not isinstance(payload, dict):
            raise TaskProviderError("labs task payload is not an object")
        return payload


def _filter_views(
    tasks: list[TaskView],
    *,
    principal_id: str | None,
    boards: Mapping[str, Board] | None,
    subnet_slugs: Collection[str] = (),
) -> list[TaskView]:
    """Drop rows this principal cannot see. No board stays hidden."""
    if not tasks:
        return tasks
    parents = {task.task_id: task.parent_task_id for task in tasks}
    board_ids = {task.task_id: task.board_id for task in tasks}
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


def _create_body(draft: TaskDraft) -> dict:
    """Labs create body. No escrow switch and no release amount."""
    body: dict = {
        "title": draft.title,
        "description": draft.description,
        "deadline_hours": draft.deadline_hours,
        "reward": draft.reward,
        "max_participants": draft.max_participants,
        "completion_mode": draft.completion_mode,
        "auto_approve": draft.auto_approve,
        "task_type": draft.task_type,
        "required_tags": list(draft.required_tags),
        "require_join_approval": draft.require_join_approval,
        "allow_repeat_by_same": draft.allow_repeat_by_same,
    }
    if draft.group_id is not None:
        body["group_id"] = draft.group_id
    if draft.board_id is not None:
        body["board_id"] = draft.board_id
    if draft.parent_task_id is not None:
        body["parent_task_id"] = draft.parent_task_id
    if draft.metadata is not None:
        body["metadata"] = draft.metadata
    return body


def _view_from_payload(payload: dict) -> TaskView:
    if not isinstance(payload, dict):
        raise TaskProviderError("labs task payload is not an object")
    task_id = payload.get("task_id")
    if not task_id:
        raise TaskProviderError("labs task payload is missing task_id")
    return TaskView(
        task_id=str(task_id),
        title=str(payload.get("title") or ""),
        description=str(payload.get("description") or ""),
        status=str(payload.get("status") or ""),
        creator_id=str(payload.get("creator_id") or ""),
        reward=str(payload.get("reward") or "0"),
        board_id=payload.get("board_id"),
        parent_task_id=_parent_id(payload),
        children=_child_ids(payload.get("children")),
        group_id=payload.get("group_id"),
    )


def _parent_id(payload: dict) -> str | None:
    direct = payload.get("parent_task_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    meta = payload.get("metadata")
    if isinstance(meta, dict):
        nested = meta.get("parent_task_id")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def _child_ids(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    ids: list[str] = []
    for item in raw:
        task_id = item.get("task_id") if isinstance(item, dict) else item
        if isinstance(task_id, str) and task_id.strip():
            ids.append(task_id.strip())
    return tuple(ids)


def _error_text(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail", response.text)
    except Exception:
        detail = response.text or f"HTTP {response.status_code}"
    return str(detail)
