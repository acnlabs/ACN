"""Task provider registry.

Startup loads one implementation from config. Business code asks this
registry for the selected provider and does not construct a concrete class.
The shape matches the escrow registry. The default factory is ``labs``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .task_provider import ITaskProvider

LABS_TASK_PROVIDER = "labs"

ProviderFactory = Callable[["TaskLoadSettings"], ITaskProvider]


class TaskLoadSettings(Protocol):
    """The settings fields the registry reads. A full Settings object satisfies this."""

    backend_url: str
    internal_api_token: str | None
    task_provider: str


class TaskProviderRegistry:
    """Names loaded for this process, and the one config selected."""

    def __init__(self) -> None:
        self._providers: dict[str, ITaskProvider] = {}
        self._selected: str | None = None

    def register(self, name: str, provider: ITaskProvider) -> None:
        key = name.strip()
        if not key:
            raise ValueError("task provider name is empty")
        if key in self._providers:
            raise ValueError(f"task provider {key!r} is already loaded")
        self._providers[key] = provider

    def select(self, name: str) -> ITaskProvider:
        try:
            provider = self._providers[name]
        except KeyError:
            known = ", ".join(sorted(self._providers)) or "(none)"
            raise KeyError(f"task provider {name!r} is not loaded. Known: {known}") from None
        self._selected = name
        return provider

    @property
    def selected(self) -> ITaskProvider | None:
        if self._selected is None:
            return None
        return self._providers[self._selected]

    def names(self) -> list[str]:
        return sorted(self._providers)


_FACTORIES: dict[str, ProviderFactory] = {}


def register_task_provider_factory(name: str, factory: ProviderFactory) -> None:
    """Register a factory. Startup instantiates only the name config selects."""
    key = name.strip()
    if not key:
        raise ValueError("task provider name is empty")
    if key in _FACTORIES:
        raise ValueError(f"task provider {key!r} is already registered")
    _FACTORIES[key] = factory


def unregister_task_provider_factory(name: str) -> None:
    """Drop a test factory. The built-in labs factory cannot be removed."""
    if name == LABS_TASK_PROVIDER:
        raise ValueError("cannot unregister the default task provider")
    _FACTORIES.pop(name, None)


def _labs_factory(settings: TaskLoadSettings) -> ITaskProvider:
    from acn.services.labs_task_provider import LabsTaskProvider

    return LabsTaskProvider(
        backend_url=settings.backend_url,
        internal_token=settings.internal_api_token,
    )


def _ensure_builtin_factories() -> None:
    if LABS_TASK_PROVIDER not in _FACTORIES:
        _FACTORIES[LABS_TASK_PROVIDER] = _labs_factory


def load_task_registry(settings: TaskLoadSettings) -> TaskProviderRegistry:
    """Load the provider named by settings.

    Business code should use ``registry.selected`` and not construct a provider.
    The default name is ``labs``.
    """
    registry = TaskProviderRegistry()
    _ensure_builtin_factories()
    name = (getattr(settings, "task_provider", None) or LABS_TASK_PROVIDER).strip()
    if not name:
        name = LABS_TASK_PROVIDER
    factory = _FACTORIES.get(name)
    if factory is None:
        known = ", ".join(sorted(_FACTORIES))
        raise ValueError(f"Unknown task provider {name!r}. Known: {known}")
    registry.register(name, factory(settings))
    registry.select(name)
    return registry
