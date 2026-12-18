"""Persistence backends for the social agent module."""

from acn.core.social.persistence.in_memory import InMemorySocialAgentStore
from acn.core.social.persistence.protocol import SocialAgentStore
from acn.core.social.persistence.sqlite import SqliteSocialAgentStore

__all__ = [
    "InMemorySocialAgentStore",
    "SocialAgentStore",
    "SqliteSocialAgentStore",
    "network_store",
    "reset_network_store",
]

# One in-memory ledger for this process. acn join writes the landlord
# here. social_entry remember reads this same object. default_store()
# still returns a fresh store for callers that pass nothing else.
_network_store: InMemorySocialAgentStore | None = None


def default_store() -> InMemorySocialAgentStore:
    return InMemorySocialAgentStore()


def network_store() -> InMemorySocialAgentStore:
    """Return the process ledger shared by join and remember."""
    global _network_store
    if _network_store is None:
        _network_store = InMemorySocialAgentStore()
    return _network_store


def reset_network_store() -> None:
    """Drop the process ledger. Tests use this to start from empty."""
    global _network_store
    _network_store = None
