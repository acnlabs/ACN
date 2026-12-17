"""Board entity: scope, audience, and the member roster.

Labs is not called. The roster is data on the entity, not a wallet.
"""

import pytest

from acn.core.entities.board import (
    Board,
    BoardAudience,
    BoardMember,
    BoardScope,
    audience,
    can_see,
    is_member,
)


def test_public_board_is_visible_to_everyone():
    board = Board(board_id="board-1", scope=BoardScope.PUBLIC)
    assert audience(board) is BoardAudience.EVERYONE
    assert board.members == ()


def test_subnet_board_is_visible_to_subnet_members():
    board = Board(board_id="board-1", scope=BoardScope.SUBNET, subnet_slug="acn")
    assert audience(board) is BoardAudience.SUBNET_MEMBERS


def test_organization_without_fence_is_visible_to_everyone():
    board = Board(
        board_id="board-1",
        scope=BoardScope.ORGANIZATION,
        organization_id="org-1",
    )
    assert audience(board) is BoardAudience.EVERYONE


def test_private_board_is_visible_to_its_roster():
    board = Board(
        board_id="board-1",
        scope=BoardScope.PRIVATE,
        members=(BoardMember("viewer"),),
    )
    assert audience(board) is BoardAudience.MEMBERS
    assert can_see(board, "viewer")
    assert not can_see(board, "stranger")


def test_organization_with_fence_is_visible_to_subnet_members():
    board = Board(
        board_id="board-1",
        scope=BoardScope.ORGANIZATION,
        organization_id="org-1",
        hard_fence=True,
    )
    assert audience(board) is BoardAudience.SUBNET_MEMBERS


def _board(scope: BoardScope, *, hard_fence: bool, on_roster: bool) -> tuple[Board, str]:
    member_id = "member"
    principal_id = member_id if on_roster else "stranger"
    kwargs: dict = {"board_id": "board-1", "scope": scope}
    if scope is BoardScope.SUBNET:
        kwargs["subnet_slug"] = "acn"
    elif scope is BoardScope.ORGANIZATION:
        kwargs["organization_id"] = "org-1"
        kwargs["hard_fence"] = hard_fence
    kwargs["members"] = (BoardMember(member_id),)
    return Board(**kwargs), principal_id


@pytest.mark.parametrize(
    ("scope", "hard_fence", "on_roster", "expected"),
    [
        (BoardScope.PUBLIC, False, True, True),
        (BoardScope.PUBLIC, False, False, True),
        (BoardScope.SUBNET, False, True, True),
        (BoardScope.SUBNET, False, False, False),
        (BoardScope.ORGANIZATION, False, True, True),
        (BoardScope.ORGANIZATION, False, False, True),
        (BoardScope.ORGANIZATION, True, True, True),
        (BoardScope.ORGANIZATION, True, False, False),
        (BoardScope.PRIVATE, False, True, True),
        (BoardScope.PRIVATE, False, False, False),
    ],
)
def test_can_see_uses_the_roster_and_the_scope(scope, hard_fence, on_roster, expected):
    board, principal_id = _board(scope, hard_fence=hard_fence, on_roster=on_roster)
    assert can_see(board, principal_id) is expected


def test_can_see_rejects_an_empty_principal():
    board = Board(board_id="board-1", scope=BoardScope.PUBLIC)
    with pytest.raises(ValueError, match="principal_id is empty"):
        can_see(board, "  ")


def test_member_roster_is_exact():
    board = Board(
        board_id="board-1",
        scope=BoardScope.PUBLIC,
        members=(BoardMember("creator"), BoardMember("viewer")),
    )
    assert is_member(board, "creator")
    assert is_member(board, "viewer")
    assert not is_member(board, "stranger")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": BoardScope.PUBLIC, "subnet_slug": "acn"},
        {"scope": BoardScope.SUBNET},
        {"scope": BoardScope.ORGANIZATION},
        {"scope": BoardScope.SUBNET, "subnet_slug": "acn", "hard_fence": True},
        {"scope": BoardScope.PRIVATE, "organization_id": "org-1"},
        {"scope": BoardScope.PRIVATE, "hard_fence": True},
        {
            "scope": BoardScope.PUBLIC,
            "members": (BoardMember("same"), BoardMember("same")),
        },
    ],
)
def test_inconsistent_board_is_rejected(kwargs):
    with pytest.raises(ValueError):
        Board(board_id="board-1", **kwargs)


def test_empty_member_id_is_rejected():
    with pytest.raises(ValueError):
        BoardMember("  ")


def test_board_has_no_money_fields():
    names = set(Board.__dataclass_fields__)
    assert names.isdisjoint({"reward", "escrow", "payout", "released_amount", "xp_policy"})
