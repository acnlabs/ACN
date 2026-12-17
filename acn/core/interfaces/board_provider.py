"""Board provider interface.

ACN defines the board shape. The selected provider reads the board that
already exists in its own store and returns a ``Board``. This interface
has no lock, release, refund, or XP award.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from acn.core.entities.board import Board
from acn.core.interfaces.task_provider import TaskCaller


class BoardProviderError(Exception):
    """The selected provider rejected or could not map a board."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class IBoardProvider(ABC):
    """Board source selected by the board registry."""

    @abstractmethod
    async def get_board(self, board_id: str, caller: TaskCaller) -> Board:
        """Read one board and its member roster."""
