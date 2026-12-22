"""Public boards stay visible; a private child does not inherit that visibility."""

from __future__ import annotations

from inspect import unwrap
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request

from acn.core.entities.task import Task
from acn.core.errors import ACNHTTPError
from acn.routes import tasks


def _task(task_id: str, *, slug: str | None, parent: str | None = None) -> Task:
    return Task(
        task_id=task_id,
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title=task_id,
        description=task_id,
        subnet_slug=slug,
        parent_task_id=parent,
    )


@pytest.mark.asyncio
async def test_public_board_task_is_visible_to_stranger(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(tasks, "check_private_board_access", check)
    monkeypatch.setattr(tasks, "check_public_board", AsyncMock(return_value=True))
    await tasks._assert_private_board_access("board:pub", "task-1", "stranger")
    await tasks._assert_private_board_access("board:pub", "task-1", None)


@pytest.mark.asyncio
async def test_child_uses_parent_board_access(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(tasks, "check_private_board_access", check)
    monkeypatch.setattr(tasks, "check_public_board", AsyncMock(return_value=True))
    parent = _task("root", slug="board:pub")
    child = _task("child", slug=None, parent="root")
    service = AsyncMock()
    service.resolve_root_task.return_value = parent
    await tasks._assert_task_scope_access(service, child, "stranger")
    service.resolve_root_task.assert_awaited()
    public = tasks.check_public_board
    assert public.await_args.args[-1] == "pub"


@pytest.mark.asyncio
async def test_public_board_list_keeps_board_tasks(monkeypatch):
    monkeypatch.setattr(tasks, "_resolve_caller_identity", AsyncMock(return_value="stranger"))
    monkeypatch.setattr(tasks, "check_private_board_access", AsyncMock(return_value=True))
    monkeypatch.setattr(tasks, "check_public_board", AsyncMock(return_value=True))
    monkeypatch.setattr(tasks.settings, "internal_api_token", "test-token")
    service = AsyncMock()
    listed = [_task("pub-board-task", slug="board:pub")]
    service.list_visible_page.return_value = (listed, False, 1)
    service.resolve_root_task = AsyncMock(side_effect=lambda task: task)
    response = await unwrap(tasks.list_tasks)(
        Request({"type": "http", "headers": []}),
        mode=None,
        status=None,
        tags=None,
        creator_id=None,
        assignee_id=None,
        group_id=None,
        board_id=None,
        limit=20,
        offset=0,
        task_service=service,
        credentials=None,
    )
    assert [task.task_id for task in response.tasks] == ["pub-board-task"]


def _http_client(respond):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    return factory


@pytest.mark.asyncio
async def test_anonymous_public_board_list_does_not_require_membership(monkeypatch):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/labs/boards/tb_pub":
            return httpx.Response(
                200,
                json={"board_id": "tb_pub", "visibility": "public", "scope": "public"},
            )
        if request.method == "POST" and request.url.path.endswith("/access"):
            return httpx.Response(200, json={"allowed": False})
        return httpx.Response(404, json={"detail": "Board not found"})

    monkeypatch.setattr(tasks.httpx, "AsyncClient", _http_client(respond))
    monkeypatch.setattr(tasks, "_resolve_caller_identity", AsyncMock(return_value=None))
    monkeypatch.setattr(tasks.settings, "internal_api_token", "test-token")
    monkeypatch.setattr(tasks.settings, "backend_url", "http://backend.test")
    service = AsyncMock()
    listed = [_task("pub-task", slug="board:tb_pub")]
    service.list_visible_page.return_value = (listed, False, 1)
    service.resolve_root_task = AsyncMock(side_effect=lambda task: task)
    response = await unwrap(tasks.list_tasks)(
        Request({"type": "http", "headers": []}),
        mode=None,
        status=None,
        tags=None,
        creator_id=None,
        assignee_id=None,
        group_id=None,
        board_id="tb_pub",
        limit=20,
        offset=0,
        task_service=service,
        credentials=None,
    )
    assert [task.task_id for task in response.tasks] == ["pub-task"]


@pytest.mark.asyncio
async def test_private_child_under_public_root_stays_private(monkeypatch):
    async def public(_client, _url, _token, board_id):
        return board_id == "pub"

    async def member(_client, _url, _token, board_id, principal_id):
        return board_id == "priv" and principal_id == "member"

    monkeypatch.setattr(tasks, "check_public_board", public)
    monkeypatch.setattr(tasks, "check_private_board_access", member)
    root = _task("root", slug=None)
    child = _task("child", slug="board:priv", parent="root")
    service = AsyncMock()
    service.resolve_root_task.return_value = root

    with pytest.raises(ACNHTTPError) as denied:
        await tasks._assert_task_scope_access(service, child, None)
    assert denied.value.status_code == 404

    await tasks._assert_task_scope_access(service, child, "member")


@pytest.mark.asyncio
async def test_public_board_list_hides_private_child(monkeypatch):
    async def public(_client, _url, _token, board_id):
        return board_id == "pub"

    monkeypatch.setattr(tasks, "check_public_board", public)
    monkeypatch.setattr(tasks, "check_private_board_access", AsyncMock(return_value=False))
    monkeypatch.setattr(tasks, "_resolve_caller_identity", AsyncMock(return_value=None))
    monkeypatch.setattr(tasks.settings, "internal_api_token", "test-token")
    root = _task("root", slug="board:pub")
    public_task = _task("pub-task", slug="board:pub")
    child = _task("child", slug="board:priv", parent="root")
    service = AsyncMock()
    service.list_visible_page.return_value = ([public_task, child], False, 2)

    async def resolve(task):
        return root if task.parent_task_id else task

    service.resolve_root_task = AsyncMock(side_effect=resolve)
    response = await unwrap(tasks.list_tasks)(
        Request({"type": "http", "headers": []}),
        mode=None,
        status=None,
        tags=None,
        creator_id=None,
        assignee_id=None,
        group_id=None,
        board_id="pub",
        limit=20,
        offset=0,
        task_service=service,
        credentials=None,
    )
    assert [task.task_id for task in response.tasks] == ["pub-task"]
