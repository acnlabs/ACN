"""Parent links: a missing parent and a cycle are rejected. Depth is not capped."""

import pytest

from acn.core.entities.task import Task
from acn.core.entities.task_tree import TaskTreeError, ensure_parent_link, subtree


def test_parent_link_round_trips_on_the_task():
    task = Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task",
        parent_task_id="root",
    )
    restored = Task.from_dict(task.to_dict())
    assert restored.parent_task_id == "root"


def test_missing_parent_is_rejected():
    with pytest.raises(TaskTreeError, match="does not exist"):
        ensure_parent_link({"root": None}, child_id="child", parent_id="missing")


def test_cycle_is_rejected():
    parents = {"a": "b", "b": "a"}
    with pytest.raises(TaskTreeError, match="cycle"):
        ensure_parent_link(parents, child_id="a", parent_id="b")


def test_subtree_lists_descendants_without_a_depth_cap():
    parents = {
        "root": None,
        "child": "root",
        "grand": "child",
        "other": "root",
    }
    assert subtree(parents, "root") == ("child", "other", "grand")
    ensure_parent_link(parents, child_id="fourth", parent_id="grand")
