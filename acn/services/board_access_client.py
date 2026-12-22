"""Resolve AgentPlanet private task board membership."""

from urllib.parse import quote

import httpx


async def check_private_board_access(
    client: httpx.AsyncClient,
    backend_url: str,
    internal_token: str,
    board_id: str,
    principal_id: str,
) -> bool:
    """Allow access only when AgentPlanet explicitly confirms membership."""
    if not internal_token:
        return False
    path = f"/admin/labs/boards/{quote(board_id, safe='')}/access"
    try:
        response = await client.post(
            f"{backend_url.rstrip('/')}{path}",
            headers={"X-Internal-Token": internal_token},
            json={"principal_id": principal_id},
            timeout=3.0,
        )
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError):
        return False
    return isinstance(result, dict) and result.get("allowed") is True


async def check_public_board(
    client: httpx.AsyncClient,
    backend_url: str,
    internal_token: str,
    board_id: str,
) -> bool:
    """True when the board record is publicly visible.

    The membership endpoint only confirms a private roster match and rejects
    an empty principal. Public visibility is the board's own ``visibility``.
    ``internal_token`` is unused: a membership credential must not make a
    private board look public.
    """
    del internal_token
    if not board_id:
        return False
    path = f"/api/labs/boards/{quote(board_id, safe='')}"
    try:
        response = await client.get(f"{backend_url.rstrip('/')}{path}", timeout=3.0)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        result = response.json()
    except ValueError:
        return False
    return isinstance(result, dict) and result.get("visibility") == "public"
