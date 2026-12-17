"""Who may see a private board. The engine asks; a plugin answers."""

from __future__ import annotations

from typing import Protocol


class BoardAccess(Protocol):
    """Membership for a board id. The engine does not know which product answers."""

    async def allow(self, board_id: str, principal_id: str) -> bool:
        """True only when this principal may see that board."""
        ...
