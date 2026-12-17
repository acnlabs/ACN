"""Labs plugin: private board membership lives on the AgentPlanet backend."""

from __future__ import annotations

import httpx

from .board_access_client import check_private_board_access


class LabsBoardAccess:
    """Ask Labs whether a principal is a member of a board. Fail closed."""

    def __init__(self, backend_url: str, internal_token: str | None) -> None:
        self.backend_url = backend_url
        self.internal_token = internal_token or ""

    async def allow(self, board_id: str, principal_id: str) -> bool:
        async with httpx.AsyncClient() as client:
            return await check_private_board_access(
                client,
                self.backend_url,
                self.internal_token,
                board_id,
                principal_id,
            )
