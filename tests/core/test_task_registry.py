"""Task provider registry: config selects the implementation.

Business code in this file only calls ``registry.selected``. Switching
providers is a factory registration plus TASK_PROVIDER, not a change
to that call.
"""

from types import SimpleNamespace

import pytest

from acn.core.interfaces.task_provider import (
    ITaskProvider,
    TaskCaller,
    TaskDraft,
    TaskPage,
    TaskReview,
    TaskSubmission,
    TaskView,
)
from acn.core.interfaces.task_registry import (
    LABS_TASK_PROVIDER,
    TaskProviderRegistry,
    load_task_registry,
    register_task_provider_factory,
    unregister_task_provider_factory,
)
from acn.services.labs_task_provider import LabsTaskProvider

FAKE_NAME = "fake_test_task"


class FakeTaskProvider(ITaskProvider):
    """In-test provider. Not a task store."""

    def __init__(self) -> None:
        self.created: list[str] = []

    async def create_task(
        self,
        draft: TaskDraft,
        caller: TaskCaller,
        *,
        idempotency_key: str | None = None,
    ) -> TaskView:
        self.created.append(draft.title)
        return TaskView(task_id="task-1", title=draft.title, status="open")

    async def get_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        return TaskView(task_id=task_id)

    async def list_tasks(
        self,
        caller: TaskCaller,
        *,
        board_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> TaskPage:
        return TaskPage(tasks=[], total=0, has_more=False)

    async def join_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        return TaskView(task_id=task_id, status="in_progress")

    async def submit_task(
        self,
        task_id: str,
        submission: TaskSubmission,
        caller: TaskCaller,
    ) -> TaskView:
        return TaskView(task_id=task_id, status="submitted")

    async def review_task(
        self,
        task_id: str,
        review: TaskReview,
        caller: TaskCaller,
    ) -> TaskView:
        return TaskView(task_id=task_id, status="completed" if review.approved else "rejected")

    async def cancel_task(self, task_id: str, caller: TaskCaller) -> TaskView:
        return TaskView(task_id=task_id, status="cancelled")


def _settings(*, provider: str = "labs") -> SimpleNamespace:
    return SimpleNamespace(
        task_provider=provider,
        backend_url="http://backend.test",
        internal_api_token="tok",
    )


def _draft() -> TaskDraft:
    return TaskDraft(
        title="Write the registry",
        description="First task provider cut",
        deadline_hours=24,
        reward="0",
    )


async def _business_creates(registry) -> TaskView:
    """The only call business code makes: take whoever config selected."""
    provider = registry.selected
    assert provider is not None
    return await provider.create_task(_draft(), TaskCaller())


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


def test_default_config_loads_labs_provider():
    registry = load_task_registry(_settings())
    provider = registry.selected
    assert isinstance(provider, LabsTaskProvider)
    assert provider.backend_url == "http://backend.test"
    assert provider.internal_token == "tok"
    assert registry.names() == [LABS_TASK_PROVIDER]


def test_blank_provider_name_falls_back_to_labs():
    registry = load_task_registry(_settings(provider="  "))
    assert isinstance(registry.selected, LabsTaskProvider)
    assert registry.names() == [LABS_TASK_PROVIDER]


def test_unknown_provider_name_is_rejected():
    with pytest.raises(ValueError, match="not-registered"):
        load_task_registry(_settings(provider="not-registered"))


def test_default_factory_cannot_be_unregistered():
    with pytest.raises(ValueError, match="cannot unregister"):
        unregister_task_provider_factory(LABS_TASK_PROVIDER)


def test_empty_factory_name_is_rejected():
    with pytest.raises(ValueError, match="empty"):
        register_task_provider_factory("  ", lambda _settings: FakeTaskProvider())


def test_registry_rejects_empty_duplicate_and_unknown_names():
    registry = TaskProviderRegistry()
    assert registry.selected is None
    assert registry.names() == []
    with pytest.raises(ValueError, match="empty"):
        registry.register(" ", FakeTaskProvider())
    registry.register("extra", FakeTaskProvider())
    with pytest.raises(ValueError, match="already loaded"):
        registry.register("extra", FakeTaskProvider())
    with pytest.raises(KeyError, match="missing"):
        registry.select("missing")


def test_duplicate_factory_name_is_rejected():
    register_task_provider_factory(FAKE_NAME, lambda _settings: FakeTaskProvider())
    try:
        with pytest.raises(ValueError, match="already registered"):
            register_task_provider_factory(FAKE_NAME, lambda _settings: FakeTaskProvider())
    finally:
        unregister_task_provider_factory(FAKE_NAME)


@pytest.mark.asyncio
async def test_second_provider_is_selected_by_config_without_business_changes():
    unregister_task_provider_factory(FAKE_NAME)
    register_task_provider_factory(FAKE_NAME, lambda _settings: FakeTaskProvider())
    try:
        fake_registry = load_task_registry(_settings(provider=FAKE_NAME))
        result = await _business_creates(fake_registry)
        assert isinstance(fake_registry.selected, FakeTaskProvider)
        assert result.task_id == "task-1"
        assert fake_registry.selected.created == ["Write the registry"]

        default_registry = load_task_registry(_settings())
        assert isinstance(default_registry.selected, LabsTaskProvider)
        assert default_registry.names() == [LABS_TASK_PROVIDER]
    finally:
        unregister_task_provider_factory(FAKE_NAME)
