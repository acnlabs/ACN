"""The task contract has no money methods.

Task execution goes through the task repository. There is no in-process
task provider registry.
"""

from acn.core.interfaces.task_provider import ITaskProvider


def test_interface_has_no_money_methods():
    assert ITaskProvider.__abstractmethods__ == frozenset(
        {
            "create_task",
            "get_task",
            "list_tasks",
            "join_task",
            "submit_task",
            "review_task",
            "cancel_task",
        }
    )
