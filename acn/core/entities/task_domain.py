"""Which tasks a principal can see.

When the caller supplies boards, the domain is the root task's board. A
child follows that board and ignores its own. A task with no resolved board
is not visible. A subnet board also opens to a principal whose subnet slug
matches. A private board, and an organization board with the fence on, stay
on the roster.

When the caller has no boards, the engine list uses the marker on the task
itself. An empty subnet slug and no board id is the public marker. A subnet
slug restricts the task to that slug. A board id is not decided here: the
product that owns the board filters before it reads the task.

This module does not read an external board store and does not store shares.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from .board import Board, BoardAudience, BoardScope, audience, is_member


def resolve_root(parents: Mapping[str, str | None], task_id: str) -> str | None:
    """Root of ``task_id``. ``None`` when the chain cycles or a parent is missing.

    ``parents`` maps each known task to its parent id. A root maps to ``None``.
    """
    if task_id not in parents:
        return None
    seen: set[str] = set()
    current = task_id
    while True:
        if current in seen:
            return None
        seen.add(current)
        if current not in parents:
            return None
        parent_id = parents[current]
        if parent_id is None:
            return current
        current = parent_id


def can_see_domain(
    board: Board | None,
    principal_id: str,
    subnet_slugs: Collection[str] = (),
) -> bool:
    """Whether this principal can see tasks whose root sits on ``board``.

    No board means the task is not visible. A roster member can always see it.
    Anyone can see a public board, and an organization board without a fence.
    A subnet board is also visible when ``subnet_slugs`` contains its slug.
    A private board stays on the roster. An organization board with the
    fence on stays on the roster, and a matching slug does not open it.
    """
    if not principal_id.strip():
        raise ValueError("principal_id is empty")
    if board is None:
        return False
    if is_member(board, principal_id):
        return True
    if audience(board) is BoardAudience.EVERYONE:
        return True
    return board.scope is BoardScope.SUBNET and board.subnet_slug in set(subnet_slugs)


def visible_task_ids(
    parents: Mapping[str, str | None],
    board_ids: Mapping[str, str | None],
    boards: Mapping[str, Board],
    *,
    principal_id: str,
    subnet_slugs: Collection[str] = (),
) -> tuple[str, ...]:
    """Task ids this principal can see, in ``parents`` order.

    Each task uses its root's board. A child board id is ignored. A cycle,
    a missing parent, or a root board id that is not in ``boards`` drops
    that task.
    """
    if not principal_id.strip():
        raise ValueError("principal_id is empty")
    slugs = set(subnet_slugs)
    visible: list[str] = []
    for task_id in parents:
        board = _resolved_board(parents, board_ids, boards, task_id)
        if board is not None and can_see_domain(board, principal_id, slugs):
            visible.append(task_id)
    return tuple(visible)


def filter_visible_ids(
    parents: Mapping[str, str | None],
    board_ids: Mapping[str, str | None],
    boards: Mapping[str, Board],
    *,
    principal_id: str | None,
    subnet_slugs: Collection[str] = (),
) -> tuple[str, ...]:
    """Ids to keep on a task list.

    A missing principal only keeps tasks whose root board is open to
    everyone. A blank principal is rejected. A task with no resolved board
    is left out.
    """
    if principal_id is None:
        visible: list[str] = []
        for task_id in parents:
            board = _resolved_board(parents, board_ids, boards, task_id)
            if board is not None and audience(board) is BoardAudience.EVERYONE:
                visible.append(task_id)
        return tuple(visible)
    return visible_task_ids(
        parents,
        board_ids,
        boards,
        principal_id=principal_id,
        subnet_slugs=subnet_slugs,
    )


def visible_ids_by_public_marker(
    parents: Mapping[str, str | None],
    board_ids: Mapping[str, str | None],
    subnet_slugs_by_task: Mapping[str, str | None],
    *,
    principal_id: str | None,
    caller_subnet_slugs: Collection[str] = (),
) -> tuple[str, ...]:
    """Ids to keep when the caller did not supply boards.

    Each task follows its root. A cycle or a missing parent drops the task.
    A root with a board id is left out. A root with an empty subnet slug is
    public. A root with a subnet slug is kept when that slug is one of
    ``caller_subnet_slugs``. A missing principal still sees public roots.
    A blank principal is rejected.
    """
    if principal_id is not None and not principal_id.strip():
        raise ValueError("principal_id is empty")
    allowed = set(caller_subnet_slugs)
    visible: list[str] = []
    for task_id in parents:
        root_id = resolve_root(parents, task_id)
        if root_id is None or board_ids.get(root_id):
            continue
        slug = (subnet_slugs_by_task.get(root_id) or "").strip()
        if not slug or (principal_id is not None and slug in allowed):
            visible.append(task_id)
    return tuple(visible)


def _resolved_board(
    parents: Mapping[str, str | None],
    board_ids: Mapping[str, str | None],
    boards: Mapping[str, Board],
    task_id: str,
) -> Board | None:
    """Root board, or ``None`` when the task has no domain to show."""
    root_id = resolve_root(parents, task_id)
    if root_id is None:
        return None
    board_id = board_ids.get(root_id)
    if not board_id:
        return None
    return boards.get(board_id)
