"""Board entity for the task engine.

A board is keyed by ``board_id``. Its scope is an organization, a subnet,
public, or private to its roster. That scope decides who can see tasks on
the board. The member
roster is part of the entity. Labs keeps the stored rows and fills this
shape. This module does not move ``task_boards``, and it has no bounty,
escrow, or payout fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class BoardScope(StrEnum):
    """Where the board hangs. Visibility comes from this, not from the task."""

    PUBLIC = "public"
    SUBNET = "subnet"
    ORGANIZATION = "organization"
    PRIVATE = "private"


class BoardAudience(StrEnum):
    """Who can see tasks on the board. Derived from scope."""

    EVERYONE = "everyone"
    SUBNET_MEMBERS = "subnet_members"
    MEMBERS = "members"


@dataclass(frozen=True, slots=True)
class BoardMember:
    """One principal on the board roster."""

    principal_id: str

    def __post_init__(self) -> None:
        if not self.principal_id.strip():
            raise ValueError("board member principal_id is empty")


@dataclass(frozen=True, slots=True)
class Board:
    """Engine-side board. The roster is who can see a closed board."""

    board_id: str
    scope: BoardScope
    members: tuple[BoardMember, ...] = ()
    subnet_slug: str | None = None
    organization_id: str | None = None
    hard_fence: bool = False

    def __post_init__(self) -> None:
        if not self.board_id.strip():
            raise ValueError("board_id is empty")
        seen: set[str] = set()
        for member in self.members:
            if member.principal_id in seen:
                raise ValueError(f"board member {member.principal_id!r} is listed twice")
            seen.add(member.principal_id)
        if self.scope is BoardScope.PUBLIC:
            if self.subnet_slug or self.organization_id or self.hard_fence:
                raise ValueError("a public board has no subnet, organization, or fence")
        elif self.scope is BoardScope.SUBNET:
            if not self.subnet_slug or self.organization_id or self.hard_fence:
                raise ValueError("a subnet board needs only subnet_slug")
        elif self.scope is BoardScope.PRIVATE:
            if self.subnet_slug or self.organization_id or self.hard_fence:
                raise ValueError("a private board has no subnet, organization, or fence")
        elif not self.organization_id or self.subnet_slug:
            raise ValueError("an organization board needs only organization_id")


def is_member(board: Board, principal_id: str) -> bool:
    """True when the principal is on this board's roster."""
    return any(member.principal_id == principal_id for member in board.members)


def audience(board: Board) -> BoardAudience:
    """Visibility class of this board, taken from its scope.

    A private board, a subnet board, and an organization board with its
    hard fence on, are closed to the member roster. A public board, and an
    organization board without a fence, are open to everyone. ``can_see``
    applies this class to one principal.
    """
    if board.scope is BoardScope.PRIVATE:
        return BoardAudience.MEMBERS
    if board.scope is BoardScope.SUBNET:
        return BoardAudience.SUBNET_MEMBERS
    if board.scope is BoardScope.ORGANIZATION and board.hard_fence:
        return BoardAudience.SUBNET_MEMBERS
    return BoardAudience.EVERYONE


def can_see(board: Board, principal_id: str) -> bool:
    """Whether this principal can see the board.

    A principal on the member roster can see it. Anyone else can see it
    only when the scope is public, or an organization without a fence.
    A private board, a subnet board, and an organization board with the
    fence on, stay closed to that roster.
    """
    if not principal_id.strip():
        raise ValueError("principal_id is empty")
    if is_member(board, principal_id):
        return True
    return audience(board) is BoardAudience.EVERYONE
