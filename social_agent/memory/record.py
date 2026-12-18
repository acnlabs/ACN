"""Shim. Forwards to acn.core.social.memory.record."""

from acn.core.social.memory.record import (
    MemoryEntry,
    MemoryKind,
    require_content,
)

__all__ = [
    "MemoryEntry",
    "MemoryKind",
    "require_content",
]
