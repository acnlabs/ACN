"""Board provider interface.

ACN defines the board shape. The selected provider reads and writes the
board that already exists in its own store and returns a ``Board``. This
interface has no lock, release, refund, or XP award.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from acn.core.entities.board import Board, BoardScope
from acn.core.interfaces.task_provider import TaskCaller


class BoardProviderError(Exception):
    """The selected provider rejected or could not map a board."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class BoardDraft:
    """What a provider needs to open a board.

    ``name`` is the label the provider stores. ``members`` are viewer
    principal ids. The creator is the caller, not an entry in this list.
    Scope fields the provider cannot store stay on this draft so the call
    can be refused instead of dropped.
    """

    name: str
    scope: BoardScope
    members: tuple[str, ...] = ()
    subnet_slug: str | None = None
    organization_id: str | None = None
    hard_fence: bool = False


class IBoardProvider(ABC):
    """Board source selected by the board registry."""

    @abstractmethod
    async def get_board(self, board_id: str, caller: TaskCaller) -> Board:
        """Read one board and its member roster."""

    @abstractmethod
    async def create_board(self, draft: BoardDraft, caller: TaskCaller) -> Board:
        """Create a board and return the engine entity."""

    @abstractmethod
    async def set_scope(
        self,
        board_id: str,
        scope: BoardScope,
        caller: TaskCaller,
        *,
        subnet_slug: str | None = None,
        organization_id: str | None = None,
        hard_fence: bool = False,
    ) -> Board:
        """Change the scope of an existing board."""

    @abstractmethod
    async def add_member(self, board_id: str, principal_id: str, caller: TaskCaller) -> Board:
        """Add one principal to the visibility roster."""

    @abstractmethod
    async def remove_member(self, board_id: str, principal_id: str, caller: TaskCaller) -> Board:
        """Remove one principal from the visibility roster."""
