"""Parent links for tasks.

A child points at one parent. The link is an id, not a share of a bounty
and not a depth limit. Callers that store tasks pass the parent map they
already have.
"""

from __future__ import annotations

from collections.abc import Mapping


class TaskTreeError(ValueError):
    """The parent is missing, or the new link would cycle."""


def ensure_parent_link(
    parents: Mapping[str, str | None],
    *,
    child_id: str,
    parent_id: str,
) -> None:
    """Reject a create whose parent is absent or repeats a task already in the chain.

    ``parents`` maps a known task id to that task's parent id. A root maps
    to ``None``. The child does not need to be in the map yet.
    """
    if not child_id.strip() or not parent_id.strip():
        raise TaskTreeError("task id is empty")
    if parent_id not in parents:
        raise TaskTreeError(f"parent {parent_id} does not exist")
    seen: set[str] = set()
    current: str | None = parent_id
    while current:
        if current == child_id or current in seen:
            raise TaskTreeError("parent link would cycle")
        seen.add(current)
        current = parents.get(current)


def subtree(parents: Mapping[str, str | None], root_id: str) -> tuple[str, ...]:
    """Descendant task ids under ``root_id``, not including the root.

    Direct children come first. There is no depth cap. A cycle already
    stored in the map is walked once.
    """
    by_parent: dict[str, list[str]] = {}
    for task_id, parent_id in parents.items():
        if parent_id:
            by_parent.setdefault(parent_id, []).append(task_id)
    ordered: list[str] = []
    seen: set[str] = set()
    queue = list(by_parent.get(root_id, []))
    while queue:
        current = queue.pop(0)
        if current in seen or current == root_id:
            continue
        seen.add(current)
        ordered.append(current)
        queue.extend(by_parent.get(current, []))
    return tuple(ordered)
