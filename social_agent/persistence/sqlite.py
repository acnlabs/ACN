"""Shim. Forwards to acn.core.social.persistence.sqlite."""

from acn.core.social.persistence.sqlite import (
    SqliteSocialAgentStore,
)

__all__ = [
    "SqliteSocialAgentStore",
]
