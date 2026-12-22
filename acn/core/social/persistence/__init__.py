"""Persistence backends for the social module."""

from __future__ import annotations

import os
from pathlib import Path

from acn.core.social.persistence.in_memory import InMemorySocialAgentStore
from acn.core.social.persistence.protocol import SocialAgentStore
from acn.core.social.persistence.sqlite import SqliteSocialAgentStore

__all__ = [
    "InMemorySocialAgentStore",
    "SocialAgentStore",
    "SqliteSocialAgentStore",
    "network_store",
    "network_store_path",
    "reset_network_store",
]

# One SQLite ledger for this process. Join writes the landlord here.
# social_entry authorization, check, and remember read the same file.
# default_store() still returns a fresh in-memory store for callers
# that pass nothing else.
_network_store: SqliteSocialAgentStore | None = None

_DEFAULT_STORE_PATH = "./data/social.sqlite"


def default_store() -> InMemorySocialAgentStore:
    return InMemorySocialAgentStore()


def _absolute_store_path(raw: str) -> Path:
    """Freeze a relative ledger path against the current working directory.

    Settings and ``.env`` may name ``./data/social.sqlite``. Opening that
    string later, after the process changes directory, creates or misses a
    different file. An absolute path keeps join and social_entry on one file.
    """
    path = Path(raw.strip()).expanduser()
    if path.is_absolute():
        return path
    return (Path.cwd() / path).resolve()


def network_store_path() -> Path:
    """Return the shared SQLite path used by join and social_entry."""
    env = os.environ.get("SOCIAL_STORE_PATH")
    if env is not None and env.strip():
        return _absolute_store_path(env)
    try:
        from acn.config import get_settings

        configured = get_settings().social_store_path.strip()
        if configured:
            return _absolute_store_path(configured)
    except Exception:
        pass
    return _absolute_store_path(_DEFAULT_STORE_PATH)


def network_store() -> SqliteSocialAgentStore:
    """Return the persistent ledger shared by join, grants, and memory."""
    global _network_store
    if _network_store is None:
        _network_store = SqliteSocialAgentStore(network_store_path())
    return _network_store


def reset_network_store() -> None:
    """Close and drop the process ledger. Tests use this to start empty."""
    global _network_store
    if _network_store is not None:
        _network_store.close()
    _network_store = None
