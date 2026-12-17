"""Task visibility follows the root board. Children do not carry their own domain."""

import pytest

from acn.core.entities.board import Board, BoardMember, BoardScope
from acn.core.entities.task_domain import (
    can_see_domain,
    resolve_root,
    visible_ids_by_public_marker,
    visible_task_ids,
)


def _board(scope: BoardScope, **kwargs: object) -> Board:
    return Board(board_id=f"board-{scope.value}", scope=scope, **kwargs)  # type: ignore[arg-type]


def test_public_board_is_visible_to_everyone():
    board = _board(BoardScope.PUBLIC, members=(BoardMember("owner"),))
    parents = {"root": None}
    boards = {board.board_id: board}
    board_ids = {"root": board.board_id}
    assert visible_task_ids(parents, board_ids, boards, principal_id="stranger") == ("root",)


def test_subnet_board_filters_by_slug():
    board = _board(
        BoardScope.SUBNET,
        subnet_slug="acn",
        members=(BoardMember("owner"),),
    )
    parents = {"root": None}
    boards = {board.board_id: board}
    board_ids = {"root": board.board_id}
    assert visible_task_ids(
        parents, board_ids, boards, principal_id="member", subnet_slugs=("acn",)
    ) == ("root",)
    assert (
        visible_task_ids(
            parents, board_ids, boards, principal_id="outsider", subnet_slugs=("other",)
        )
        == ()
    )
    assert visible_task_ids(parents, board_ids, boards, principal_id="owner") == ("root",)


def test_private_board_is_visible_only_to_members():
    board = _board(BoardScope.PRIVATE, members=(BoardMember("owner"), BoardMember("viewer")))
    parents = {"root": None}
    boards = {board.board_id: board}
    board_ids = {"root": board.board_id}
    assert visible_task_ids(parents, board_ids, boards, principal_id="viewer") == ("root",)
    assert visible_task_ids(parents, board_ids, boards, principal_id="stranger") == ()


def test_fenced_organization_stays_on_the_roster():
    fenced = Board(
        board_id="board-fenced",
        scope=BoardScope.ORGANIZATION,
        organization_id="org-1",
        hard_fence=True,
        members=(BoardMember("owner"),),
    )
    open_org = Board(
        board_id="board-open",
        scope=BoardScope.ORGANIZATION,
        organization_id="org-1",
        members=(BoardMember("owner"),),
    )
    parents = {"fenced": None, "open": None}
    assert visible_task_ids(
        parents,
        {"fenced": fenced.board_id, "open": open_org.board_id},
        {fenced.board_id: fenced, open_org.board_id: open_org},
        principal_id="stranger",
        subnet_slugs=("acn",),
    ) == ("open",)
    assert "fenced" in visible_task_ids(
        parents,
        {"fenced": fenced.board_id, "open": open_org.board_id},
        {fenced.board_id: fenced, open_org.board_id: open_org},
        principal_id="owner",
    )


def test_child_inherits_the_parent_domain():
    private = _board(BoardScope.PRIVATE, members=(BoardMember("owner"),))
    public = _board(BoardScope.PUBLIC)
    parents = {"root": None, "child": "root"}
    boards = {private.board_id: private, public.board_id: public}
    board_ids = {"root": private.board_id, "child": public.board_id}
    assert visible_task_ids(parents, board_ids, boards, principal_id="stranger") == ()
    assert visible_task_ids(parents, board_ids, boards, principal_id="owner") == ("root", "child")

    swapped = {"root": public.board_id, "child": private.board_id}
    assert visible_task_ids(parents, swapped, boards, principal_id="stranger") == ("root", "child")


def test_cycle_and_orphan_are_hidden():
    public = _board(BoardScope.PUBLIC)
    parents = {"a": "b", "b": "a", "orphan": "missing", "root": None}
    board_ids = {"a": public.board_id, "b": public.board_id, "orphan": public.board_id, "root": public.board_id}
    visible = visible_task_ids(
        parents, board_ids, {public.board_id: public}, principal_id="stranger"
    )
    assert visible == ("root",)
    assert resolve_root(parents, "a") is None
    assert resolve_root(parents, "orphan") is None
    assert resolve_root(parents, "root") == "root"


def test_task_without_a_board_is_hidden():
    public = _board(BoardScope.PUBLIC)
    parents = {"loose": None, "rooted": None}
    visible = visible_task_ids(
        parents,
        {"rooted": public.board_id},
        {public.board_id: public},
        principal_id="stranger",
    )
    assert visible == ("rooted",)
    assert can_see_domain(None, "stranger") is False


def test_public_marker_keeps_a_task_with_no_board_and_no_subnet():
    parents = {"public": None, "boarded": None, "subnet": None, "child": "public"}
    visible = visible_ids_by_public_marker(
        parents,
        {"public": None, "boarded": "board-1", "subnet": None, "child": "board-child"},
        {"public": None, "boarded": None, "subnet": "acn", "child": None},
        principal_id=None,
    )
    assert visible == ("public", "child")


def test_public_marker_opens_a_subnet_task_to_that_slug():
    parents = {"subnet": None}
    board_ids = {"subnet": None}
    subnets = {"subnet": "acn"}
    assert (
        visible_ids_by_public_marker(
            parents, board_ids, subnets, principal_id="member", caller_subnet_slugs=("acn",)
        )
        == ("subnet",)
    )
    assert (
        visible_ids_by_public_marker(
            parents, board_ids, subnets, principal_id="outsider", caller_subnet_slugs=("other",)
        )
        == ()
    )
    assert visible_ids_by_public_marker(parents, board_ids, subnets, principal_id=None) == ()


def test_missing_board_is_hidden_and_blank_principal_is_rejected():
    parents = {"root": None}
    assert visible_task_ids(parents, {"root": "missing-board"}, {}, principal_id="stranger") == ()
    with pytest.raises(ValueError, match="principal_id is empty"):
        can_see_domain(None, "  ")
