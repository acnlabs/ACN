"""LabsTaskProvider delegates to existing Labs task routes and does not call escrow."""

from __future__ import annotations

import json

import httpx
import pytest

from acn.core.entities.board import Board, BoardScope
from acn.core.interfaces.task_provider import (
    TaskCaller,
    TaskDraft,
    TaskProviderError,
    TaskReview,
    TaskSubmission,
    TaskView,
)
from acn.services.labs_task_provider import LabsTaskProvider

_MONEY_KEYS = frozenset(
    {"use_escrow", "escrow_id", "released_amount", "lock", "release", "refund"}
)


class _Response:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _Client:
    def __init__(self, response: _Response) -> None:
        self.response = response
        self.calls: list[dict] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def request(self, method: str, url: str, **kwargs: object) -> _Response:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response


def _install(monkeypatch: pytest.MonkeyPatch, response: _Response) -> list[_Client]:
    clients: list[_Client] = []

    def factory(*args: object, **kwargs: object) -> _Client:
        client = _Client(response)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return clients


def _provider() -> LabsTaskProvider:
    return LabsTaskProvider(backend_url="http://backend.test/", internal_token="tok")


def _draft() -> TaskDraft:
    return TaskDraft(
        title="Child task",
        description="Split from the root",
        deadline_hours=12,
        reward="50",
        group_id="group-1",
        board_id="tb_board",
        parent_task_id="task-root",
    )


def _caller() -> TaskCaller:
    return TaskCaller(authorization="Bearer user-token")


@pytest.mark.asyncio
async def test_create_delegates_to_labs_without_escrow_fields(monkeypatch: pytest.MonkeyPatch):
    clients = _install(
        monkeypatch,
        _Response(
            201,
            {
                "task_id": "task-child",
                "title": "Child task",
                "status": "open",
                "creator_id": "human-1",
                "reward": "50",
                "board_id": "tb_board",
                "group_id": "group-1",
                "escrow_id": "should-not-surface",
                "use_escrow": False,
            },
        ),
    )
    view = await _provider().create_task(_draft(), _caller(), idempotency_key="key-1")

    call = clients[0].calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://backend.test/api/labs/tasks"
    body = call["json"]
    assert isinstance(body, dict)
    assert body["board_id"] == "tb_board"
    assert body["parent_task_id"] == "task-root"
    assert body["group_id"] == "group-1"
    assert _MONEY_KEYS.isdisjoint(body)
    headers = call["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer user-token"
    assert headers["X-Internal-Token"] == "tok"
    assert headers["Idempotency-Key"] == "key-1"
    assert view == TaskView(
        task_id="task-child",
        title="Child task",
        status="open",
        creator_id="human-1",
        reward="50",
        board_id="tb_board",
        group_id="group-1",
    )
    assert "escrow_id" not in TaskView.model_fields
    assert "use_escrow" not in TaskView.model_fields


@pytest.mark.asyncio
async def test_get_task_reads_parent_and_child_ids(monkeypatch: pytest.MonkeyPatch):
    clients = _install(
        monkeypatch,
        _Response(
            200,
            {
                "task_id": "task-root",
                "title": "Root",
                "status": "open",
                "creator_id": "human-1",
                "reward": "100",
                "children": [
                    {
                        "task_id": "task-child",
                        "title": "Child",
                        "amount": 40,
                        "status": "proposed",
                        "created_by": "human-1",
                    }
                ],
            },
        ),
    )
    view = await _provider().get_task("task-root", _caller())
    assert clients[0].calls[0]["url"] == "http://backend.test/api/labs/tasks/task-root"
    assert view.children == ("task-child",)
    assert view.parent_task_id is None
    assert "amount" not in TaskView.model_fields
    assert "share_status" not in TaskView.model_fields


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "path", "kwargs"),
    [
        ("get_task", "/api/labs/tasks/task-1", {}),
        ("join_task", "/api/labs/tasks/task-1/join", {}),
        (
            "submit_task",
            "/api/labs/tasks/task-1/submit",
            {"submission": TaskSubmission(body={"text": "done"})},
        ),
        (
            "review_task",
            "/api/labs/tasks/task-1/review",
            {"review": TaskReview(approved=True, notes="ok", agent_id="agent-1")},
        ),
        ("cancel_task", "/api/labs/tasks/task-1/cancel", {}),
    ],
)
async def test_lifecycle_routes_stay_on_labs_tasks(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    path: str,
    kwargs: dict,
):
    clients = _install(monkeypatch, _Response(200, {"task_id": "task-1", "status": "open"}))
    method = getattr(_provider(), method_name)
    view = await method("task-1", caller=_caller(), **kwargs)

    call = clients[0].calls[0]
    assert call["url"] == f"http://backend.test{path}"
    assert "/escrow" not in call["url"]
    body = call["json"]
    if method_name == "review_task":
        assert body == {"approved": True, "notes": "ok", "agent_id": "agent-1"}
        assert "participation_id" not in body
    if method_name == "submit_task":
        assert body == {"text": "done"}
    assert view.task_id == "task-1"


@pytest.mark.asyncio
async def test_list_passes_board_scope(monkeypatch: pytest.MonkeyPatch):
    clients = _install(
        monkeypatch,
        _Response(
            200,
            {
                "tasks": [{"task_id": "task-1", "board_id": "tb_board", "status": "open"}],
                "total": 1,
                "has_more": False,
            },
        ),
    )
    page = await _provider().list_tasks(
        _caller(),
        board_id="tb_board",
        limit=10,
        offset=5,
        principal_id="stranger",
        boards={"tb_board": Board(board_id="tb_board", scope=BoardScope.PUBLIC)},
    )

    call = clients[0].calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "http://backend.test/api/labs/tasks"
    assert call["params"] == {"limit": 10, "offset": 5, "board_id": "tb_board"}
    assert page.total == 1
    assert page.tasks[0].board_id == "tb_board"
    assert page.has_more is False


@pytest.mark.asyncio
async def test_list_without_total_counts_rows(monkeypatch: pytest.MonkeyPatch):
    _install(monkeypatch, _Response(200, {"tasks": [{"task_id": "task-1"}], "has_more": True}))
    page = await _provider().list_tasks(_caller())
    assert page.tasks == []
    assert page.total == 0
    assert page.has_more is True


@pytest.mark.asyncio
async def test_labs_rejection_surfaces_status(monkeypatch: pytest.MonkeyPatch):
    _install(monkeypatch, _Response(422, {"detail": "Board is archived"}))
    with pytest.raises(TaskProviderError, match="archived") as raised:
        await _provider().get_task("task-1", _caller())
    assert raised.value.status_code == 422


@pytest.mark.asyncio
async def test_create_forwards_metadata(monkeypatch: pytest.MonkeyPatch):
    clients = _install(monkeypatch, _Response(201, {"task_id": "task-1"}))
    draft = _draft().model_copy(update={"metadata": {"kind": "split"}})
    await _provider().create_task(draft, _caller())
    body = clients[0].calls[0]["json"]
    assert isinstance(body, dict)
    assert body["metadata"] == {"kind": "split"}


@pytest.mark.asyncio
async def test_list_hides_a_task_with_no_board_and_follows_the_parent(monkeypatch: pytest.MonkeyPatch):
    _install(
        monkeypatch,
        _Response(
            200,
            {
                "tasks": [
                    {"task_id": "loose", "status": "open"},
                    {"task_id": "open-root", "board_id": "board-public", "status": "open"},
                    {"task_id": "root", "board_id": "board-private", "status": "open"},
                    {
                        "task_id": "child",
                        "parent_task_id": "root",
                        "board_id": "board-public",
                        "status": "open",
                    },
                ],
                "total": 3,
            },
        ),
    )
    private = Board(
        board_id="board-private",
        scope=BoardScope.PRIVATE,
        members=(),
    )
    public = Board(board_id="board-public", scope=BoardScope.PUBLIC)
    page = await _provider().list_tasks(
        _caller(),
        principal_id="stranger",
        boards={private.board_id: private, public.board_id: public},
    )
    assert [task.task_id for task in page.tasks] == ["open-root"]
    assert page.total == 1


@pytest.mark.asyncio
async def test_list_rejects_a_non_list_tasks_field(monkeypatch: pytest.MonkeyPatch):
    _install(monkeypatch, _Response(200, {"tasks": "nope"}))
    with pytest.raises(TaskProviderError, match="tasks"):
        await _provider().list_tasks(_caller())


@pytest.mark.asyncio
async def test_list_rejects_a_non_object_row(monkeypatch: pytest.MonkeyPatch):
    _install(monkeypatch, _Response(200, {"tasks": ["task-1"], "total": "1"}))
    with pytest.raises(TaskProviderError, match="not an object"):
        await _provider().list_tasks(_caller())


@pytest.mark.asyncio
async def test_transport_error_is_a_provider_error(monkeypatch: pytest.MonkeyPatch):
    class _Down:
        async def __aenter__(self) -> _Down:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def request(self, *args: object, **kwargs: object) -> _Response:
            raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Down())
    with pytest.raises(TaskProviderError, match="down") as raised:
        await _provider().get_task("task-1", _caller())
    assert raised.value.status_code is None


@pytest.mark.asyncio
async def test_non_json_success_is_rejected(monkeypatch: pytest.MonkeyPatch):
    class _NotJson:
        status_code = 200
        text = "nope"

        def json(self) -> dict:
            raise ValueError("nope")

    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def request(self, *args: object, **kwargs: object) -> _NotJson:
            return _NotJson()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Client())
    with pytest.raises(TaskProviderError, match="not json"):
        await _provider().get_task("task-1", _caller())


@pytest.mark.asyncio
async def test_error_without_json_uses_response_text(monkeypatch: pytest.MonkeyPatch):
    class _Plain:
        status_code = 500
        text = "backend down"

        def json(self) -> dict:
            raise ValueError("nope")

    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def request(self, *args: object, **kwargs: object) -> _Plain:
            return _Plain()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Client())
    with pytest.raises(TaskProviderError, match="backend down") as raised:
        await _provider().cancel_task("task-1", _caller())
    assert raised.value.status_code == 500


@pytest.mark.asyncio
async def test_missing_task_id_is_rejected(monkeypatch: pytest.MonkeyPatch):
    _install(monkeypatch, _Response(200, {"title": "no id"}))
    with pytest.raises(TaskProviderError, match="task_id"):
        await _provider().get_task("task-1", _caller())
