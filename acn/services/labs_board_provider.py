"""Labs board provider.

First ``IBoardProvider``. Board rows stay in backend ``task_boards``.
This class calls the existing ``/api/labs/boards/{board_id}`` route and
maps the payload onto the engine ``Board``. It does not write the board,
and it does not call escrow.
"""

from __future__ import annotations

import httpx
import structlog

from acn.core.entities.board import Board, BoardMember, BoardScope
from acn.core.interfaces.board_provider import BoardProviderError, IBoardProvider
from acn.core.interfaces.task_provider import TaskCaller

logger = structlog.get_logger()

_BOARDS_PATH = "/api/labs/boards"


class LabsBoardProvider(IBoardProvider):
    """Reads one Labs board and returns the engine entity."""

    def __init__(
        self,
        backend_url: str,
        timeout: float = 30.0,
        internal_token: str | None = None,
    ) -> None:
        self.backend_url = backend_url.rstrip("/")
        self.timeout = timeout
        self.internal_token = internal_token

    async def get_board(self, board_id: str, caller: TaskCaller) -> Board:
        if not board_id.strip():
            raise BoardProviderError("board_id is empty")
        payload = await self._request("GET", f"{_BOARDS_PATH}/{board_id}", caller)
        return board_from_labs(payload)

    def _headers(self, caller: TaskCaller) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.internal_token:
            headers["X-Internal-Token"] = self.internal_token
        if caller.authorization:
            headers["Authorization"] = caller.authorization
        return headers

    async def _request(self, method: str, path: str, caller: TaskCaller) -> dict:
        url = f"{self.backend_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                response = await client.request(method, url, headers=self._headers(caller))
        except httpx.RequestError as exc:
            logger.warning("labs_board_provider_transport_error", path=path, error=str(exc))
            raise BoardProviderError(str(exc)) from exc
        if response.status_code >= 400:
            message = _error_text(response)
            logger.warning(
                "labs_board_provider_rejected",
                path=path,
                status_code=response.status_code,
                error=message,
            )
            raise BoardProviderError(message, status_code=response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise BoardProviderError("labs board payload is not json") from exc
        if not isinstance(payload, dict):
            raise BoardProviderError("labs board payload is not an object")
        return payload


def board_from_labs(payload: dict) -> Board:
    """Map a Labs board response onto the engine entity.

    Members are the creator, viewers, and publishers, in that order, with
    duplicates removed. A public row with no subnet or organization is a
    public board. ``subnet_slug`` and ``organization_id`` select those
    scopes when the payload carries them. A private row without either
    scope becomes a private board: only the creator and viewers are on
    the roster, and the mapping is logged. Publishers stay off that
    roster because they are a publish grant. XP, official, and bounty
    fields are ignored.
    """
    if not isinstance(payload, dict):
        raise BoardProviderError("labs board payload is not an object")
    board_id = payload.get("board_id")
    if not board_id:
        raise BoardProviderError("labs board payload is missing board_id")
    members = _members(payload)
    subnet_slug = _text(payload.get("subnet_slug"))
    organization_id = _text(payload.get("organization_id"))
    if subnet_slug and organization_id:
        raise BoardProviderError("labs board payload sets both subnet and organization")
    if subnet_slug:
        return Board(
            board_id=str(board_id),
            scope=BoardScope.SUBNET,
            subnet_slug=subnet_slug,
            members=members,
        )
    if organization_id:
        return Board(
            board_id=str(board_id),
            scope=BoardScope.ORGANIZATION,
            organization_id=organization_id,
            hard_fence=bool(payload.get("hard_fence")),
            members=members,
        )
    visibility = str(payload.get("visibility") or "public")
    if visibility == "public":
        return Board(board_id=str(board_id), scope=BoardScope.PUBLIC, members=members)
    if visibility == "private":
        roster = _members(payload, list_keys=("viewer_ids",))
        logger.info(
            "labs_board_mapped_private",
            board_id=str(board_id),
            member_count=len(roster),
        )
        return Board(board_id=str(board_id), scope=BoardScope.PRIVATE, members=roster)
    raise BoardProviderError(
        f"labs board visibility {visibility!r} has no subnet or organization"
    )


def _members(
    payload: dict,
    *,
    list_keys: tuple[str, ...] = ("viewer_ids", "publisher_ids"),
) -> tuple[BoardMember, ...]:
    ordered: list[str] = []
    creator = _text(payload.get("creator_id"))
    if creator:
        ordered.append(creator)
    for key in list_keys:
        values = payload.get(key) or []
        if not isinstance(values, list):
            raise BoardProviderError(f"labs board {key} is not a list")
        for value in values:
            text = _text(value)
            if text:
                ordered.append(text)
    seen: set[str] = set()
    members: list[BoardMember] = []
    for principal_id in ordered:
        if principal_id in seen:
            continue
        seen.add(principal_id)
        members.append(BoardMember(principal_id))
    return tuple(members)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _error_text(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail", response.text)
    except Exception:
        detail = response.text or f"HTTP {response.status_code}"
    return str(detail)
