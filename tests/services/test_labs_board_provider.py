"""LabsBoardProvider maps existing Labs board payloads and does not call escrow."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import structlog

from acn.core.entities.board import BoardAudience, BoardScope, audience, can_see, is_member
from acn.core.interfaces.board_provider import BoardDraft, BoardProviderError
from acn.core.interfaces.board_registry import LABS_BOARD_PROVIDER, load_board_registry
from acn.core.interfaces.task_provider import TaskCaller
from acn.services.labs_board_provider import LabsBoardProvider, board_from_labs

_MONEY_KEYS = frozenset(
    {"use_escrow", "escrow_id", "released_amount", "lock", "release", "refund", "xp_policy"}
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


def _provider() -> LabsBoardProvider:
    return LabsBoardProvider(backend_url="http://backend.test/", internal_token="tok")


def _caller() -> TaskCaller:
    return TaskCaller(authorization="Bearer user-token")


def _public_payload() -> dict:
    return {
        "board_id": "tb_board",
        "visibility": "public",
        "creator_id": "creator",
        "viewer_ids": ["creator", "viewer"],
        "publisher_ids": ["publisher"],
        "official": True,
        "xp_eligible": True,
        "xp_policy": {"default": 10},
    }


def test_public_payload_maps_scope_and_deduped_roster():
    board = board_from_labs(_public_payload())
    assert board.board_id == "tb_board"
    assert board.scope is BoardScope.PUBLIC
    assert [member.principal_id for member in board.members] == [
        "creator",
        "viewer",
        "publisher",
    ]
    assert is_member(board, "viewer")
    assert not is_member(board, "stranger")
    assert audience(board) is BoardAudience.EVERYONE


def test_subnet_and_organization_payloads_select_those_scopes():
    subnet = board_from_labs({**_public_payload(), "subnet_slug": "acn"})
    assert subnet.scope is BoardScope.SUBNET
    assert subnet.subnet_slug == "acn"
    assert audience(subnet) is BoardAudience.SUBNET_MEMBERS

    fenced = board_from_labs(
        {
            "board_id": "tb_org",
            "visibility": "private",
            "creator_id": "owner",
            "organization_id": "org-1",
            "hard_fence": True,
            "viewer_ids": ["member"],
        }
    )
    assert fenced.scope is BoardScope.ORGANIZATION
    assert fenced.hard_fence is True
    assert [member.principal_id for member in fenced.members] == ["owner", "member"]
    assert audience(fenced) is BoardAudience.SUBNET_MEMBERS


def test_private_payload_without_scope_maps_to_the_roster():
    payload = {
        "board_id": "tb_private",
        "visibility": "private",
        "creator_id": "owner",
        "viewer_ids": ["viewer", "owner"],
        "publisher_ids": ["publisher"],
    }
    with structlog.testing.capture_logs() as logs:
        board = board_from_labs(payload)
    assert board.scope is BoardScope.PRIVATE
    assert board.subnet_slug is None
    assert board.organization_id is None
    assert [member.principal_id for member in board.members] == ["owner", "viewer"]
    assert audience(board) is BoardAudience.MEMBERS
    assert can_see(board, "viewer")
    assert not can_see(board, "publisher")
    assert not can_see(board, "stranger")
    assert any(entry["event"] == "labs_board_mapped_private" for entry in logs)


@pytest.mark.asyncio
async def test_get_board_reads_the_labs_route_without_money_fields(monkeypatch):
    clients = _install(monkeypatch, _Response(200, _public_payload()))
    board = await _provider().get_board("tb_board", _caller())
    call = clients[0].calls[0]
    assert board.scope is BoardScope.PUBLIC
    assert call["method"] == "GET"
    assert call["url"] == "http://backend.test/api/labs/boards/tb_board"
    assert call["headers"]["X-Internal-Token"] == "tok"
    assert call["headers"]["Authorization"] == "Bearer user-token"
    assert _MONEY_KEYS.isdisjoint(call)


@pytest.mark.asyncio
async def test_missing_board_raises_provider_error(monkeypatch):
    _install(monkeypatch, _Response(404, {"detail": "Board not found"}))
    with pytest.raises(BoardProviderError, match="Board not found") as raised:
        await _provider().get_board("tb_missing", _caller())
    assert raised.value.status_code == 404


def _created(visibility: str) -> dict:
    return {
        "board_id": "tb_new",
        "visibility": visibility,
        "creator_id": "creator",
        "viewer_ids": ["viewer"],
        "publisher_ids": [],
        "name": "Alpha",
    }


@pytest.mark.asyncio
async def test_create_public_board_posts_the_labs_route(monkeypatch):
    clients = _install(monkeypatch, _Response(201, _created("public")))
    board = await _provider().create_board(
        BoardDraft(name="Alpha", scope=BoardScope.PUBLIC, members=("viewer", "viewer")),
        _caller(),
    )
    call = clients[0].calls[0]
    assert board.scope is BoardScope.PUBLIC
    assert [member.principal_id for member in board.members] == ["creator", "viewer"]
    assert call["method"] == "POST"
    assert call["url"] == "http://backend.test/api/labs/boards"
    assert call["json"] == {"name": "Alpha", "visibility": "public", "viewer_ids": ["viewer"]}
    assert _MONEY_KEYS.isdisjoint(call["json"])


@pytest.mark.asyncio
async def test_create_private_board_posts_the_private_route(monkeypatch):
    clients = _install(monkeypatch, _Response(201, _created("private")))
    board = await _provider().create_board(
        BoardDraft(name="Alpha", scope=BoardScope.PRIVATE, members=("viewer",)),
        _caller(),
    )
    call = clients[0].calls[0]
    assert board.scope is BoardScope.PRIVATE
    assert can_see(board, "viewer")
    assert not can_see(board, "stranger")
    assert call["url"] == "http://backend.test/api/labs/boards/private"
    assert call["json"]["visibility"] == "private"
    assert "publisher_ids" not in call["json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [422, 500])
async def test_create_board_raises_when_labs_returns_an_error(monkeypatch, status_code):
    clients = _install(
        monkeypatch,
        _Response(status_code, {"detail": "board create failed"}),
    )
    with pytest.raises(BoardProviderError, match="board create failed") as raised:
        await _provider().create_board(
            BoardDraft(name="Alpha", scope=BoardScope.PUBLIC, members=("viewer",)),
            _caller(),
        )
    assert raised.value.status_code == status_code
    call = clients[0].calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://backend.test/api/labs/boards"


@pytest.mark.asyncio
async def test_create_subnet_board_is_refused_without_a_request(monkeypatch):
    clients = _install(monkeypatch, _Response(201, _created("public")))
    with pytest.raises(BoardProviderError, match="cannot be created"):
        await _provider().create_board(
            BoardDraft(name="Alpha", scope=BoardScope.SUBNET, subnet_slug="acn"),
            _caller(),
        )
    assert clients == []


def _written(**extra: object) -> dict:
    payload = {
        "board_id": "tb_board",
        "visibility": "private",
        "creator_id": "creator",
        "viewer_ids": ["viewer"],
        "publisher_ids": [],
    }
    payload.update(extra)
    return payload


@pytest.mark.asyncio
async def test_set_scope_patches_visibility(monkeypatch):
    clients = _install(monkeypatch, _Response(200, _written()))
    board = await _provider().set_scope("tb_board", BoardScope.PRIVATE, _caller())
    call = clients[0].calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == "http://backend.test/api/labs/boards/tb_board/visibility"
    assert call["json"] == {
        "scope": "private",
        "subnet_slug": None,
        "organization_id": None,
        "hard_fence": False,
    }
    assert board.scope is BoardScope.PRIVATE
    assert [member.principal_id for member in board.members] == ["creator", "viewer"]


@pytest.mark.asyncio
async def test_set_scope_sends_subnet_slug(monkeypatch):
    clients = _install(
        monkeypatch,
        _Response(200, _written(visibility="private", subnet_slug="acn")),
    )
    board = await _provider().set_scope(
        "tb_board",
        BoardScope.SUBNET,
        _caller(),
        subnet_slug="acn",
    )
    assert clients[0].calls[0]["json"]["scope"] == "subnet"
    assert clients[0].calls[0]["json"]["subnet_slug"] == "acn"
    assert board.scope is BoardScope.SUBNET
    assert board.subnet_slug == "acn"


@pytest.mark.asyncio
async def test_add_member_posts_one_viewer(monkeypatch):
    clients = _install(monkeypatch, _Response(200, _written()))
    board = await _provider().add_member("tb_board", "viewer", _caller())
    call = clients[0].calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://backend.test/api/labs/boards/tb_board/viewers"
    assert call["json"] == {"principal_id": "viewer"}
    assert is_member(board, "viewer")


@pytest.mark.asyncio
async def test_remove_member_deletes_one_viewer(monkeypatch):
    clients = _install(monkeypatch, _Response(200, _written(viewer_ids=[])))
    board = await _provider().remove_member("tb_board", "auth0|viewer", _caller())
    call = clients[0].calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == "http://backend.test/api/labs/boards/tb_board/viewers/auth0%7Cviewer"
    assert "json" not in call
    assert not is_member(board, "auth0|viewer")


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [422, 500])
async def test_write_errors_keep_the_backend_status(monkeypatch, status_code):
    clients = _install(monkeypatch, _Response(status_code, {"detail": "viewer list is full"}))
    with pytest.raises(BoardProviderError, match="viewer list is full") as raised:
        await _provider().add_member("tb_board", "viewer", _caller())
    assert raised.value.status_code == status_code
    assert clients[0].calls[0]["method"] == "POST"


def test_registry_selects_labs_by_default():
    registry = load_board_registry(
        SimpleNamespace(backend_url="http://backend.test", internal_api_token=None)
    )
    assert isinstance(registry.selected, LabsBoardProvider)
    assert LABS_BOARD_PROVIDER == "labs"
