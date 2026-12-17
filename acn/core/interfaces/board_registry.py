"""Board provider registry.

Startup can load one implementation from config. Business code asks this
registry for the selected provider and does not construct a concrete class.
The default factory is ``labs``. This registry does not select an escrow
provider and does not move board rows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .board_provider import IBoardProvider

LABS_BOARD_PROVIDER = "labs"

BoardFactory = Callable[["BoardLoadSettings"], IBoardProvider]


class BoardLoadSettings(Protocol):
    """Settings the registry reads. A full Settings object satisfies this."""

    backend_url: str
    internal_api_token: str | None


class BoardProviderRegistry:
    """Names loaded for this process, and the one config selected."""

    def __init__(self) -> None:
        self._providers: dict[str, IBoardProvider] = {}
        self._selected: str | None = None

    def register(self, name: str, provider: IBoardProvider) -> None:
        key = name.strip()
        if not key:
            raise ValueError("board provider name is empty")
        if key in self._providers:
            raise ValueError(f"board provider {key!r} is already loaded")
        self._providers[key] = provider

    def select(self, name: str) -> IBoardProvider:
        try:
            provider = self._providers[name]
        except KeyError:
            known = ", ".join(sorted(self._providers)) or "(none)"
            raise KeyError(f"board provider {name!r} is not loaded. Known: {known}") from None
        self._selected = name
        return provider

    @property
    def selected(self) -> IBoardProvider | None:
        if self._selected is None:
            return None
        return self._providers[self._selected]


_FACTORIES: dict[str, BoardFactory] = {}


def register_board_provider_factory(name: str, factory: BoardFactory) -> None:
    key = name.strip()
    if not key:
        raise ValueError("board provider name is empty")
    if key in _FACTORIES:
        raise ValueError(f"board provider {key!r} is already registered")
    _FACTORIES[key] = factory


def _labs_factory(settings: BoardLoadSettings) -> IBoardProvider:
    from acn.services.labs_board_provider import LabsBoardProvider

    return LabsBoardProvider(
        backend_url=settings.backend_url,
        internal_token=settings.internal_api_token,
    )


def _ensure_builtin_factories() -> None:
    if LABS_BOARD_PROVIDER not in _FACTORIES:
        _FACTORIES[LABS_BOARD_PROVIDER] = _labs_factory


def load_board_registry(settings: BoardLoadSettings) -> BoardProviderRegistry:
    """Load the Labs board provider.

    The name stays ``labs``. There is no second store in this process.
    """
    registry = BoardProviderRegistry()
    _ensure_builtin_factories()
    name = (getattr(settings, "board_provider", None) or LABS_BOARD_PROVIDER).strip()
    if not name:
        name = LABS_BOARD_PROVIDER
    factory = _FACTORIES.get(name)
    if factory is None:
        known = ", ".join(sorted(_FACTORIES))
        raise ValueError(f"Unknown board provider {name!r}. Known: {known}")
    registry.register(name, factory(settings))
    registry.select(name)
    return registry
