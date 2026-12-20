"""Create accepts parent_task_id and the response returns it."""

import pytest
from pydantic import ValidationError

from acn.core.entities.task import Task
from acn.routes.tasks import TaskCreateRequest, _task_to_response


def _body(**overrides: object) -> TaskCreateRequest:
    values: dict = {
        "title": "Valid title",
        "description": "x" * 50,
        "deadline_hours": 24,
        "reward": "10",
    }
    values.update(overrides)
    return TaskCreateRequest(**values)


def test_create_request_accepts_parent_task_id() -> None:
    body = _body(parent_task_id="parent-1")
    assert body.parent_task_id == "parent-1"


def test_blank_parent_task_id_is_a_root() -> None:
    body = _body(parent_task_id="   ")
    assert body.parent_task_id is None


def test_scientific_reward_is_rejected_by_the_create_model() -> None:
    with pytest.raises(ValidationError):
        _body(reward="1e-63")


def test_response_returns_the_parent_field() -> None:
    task = Task(
        task_id="child",
        creator_type="human",
        creator_id="owner",
        creator_name="Owner",
        title="Child",
        description="A child task long enough",
        parent_task_id="parent-1",
        metadata={"note": "x"},
    )
    resp = _task_to_response(task)
    assert resp.parent_task_id == "parent-1"
    assert resp.metadata == {"note": "x"}
