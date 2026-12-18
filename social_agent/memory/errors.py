"""Shim. Forwards to acn.core.social.memory.errors."""

from acn.core.social.memory.errors import (
    MemoryError,
    MemoryNotFound,
)

__all__ = [
    "MemoryError",
    "MemoryNotFound",
]
