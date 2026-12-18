"""Per-subject memory and cognition.

Slices hang off ``TenantKey`` (``agent_id × subject``). One subject cannot
read another subject's slice on the same agent. Transcripts stay in the
gateway or the network core.
"""

from acn.core.social.memory.errors import MemoryError, MemoryNotFound
from acn.core.social.memory.record import MemoryEntry, MemoryKind
from acn.core.social.memory.store import MEMORY_WRITE_ACTION, MemoryStore

__all__ = [
    "MEMORY_WRITE_ACTION",
    "MemoryEntry",
    "MemoryError",
    "MemoryKind",
    "MemoryNotFound",
    "MemoryStore",
]
