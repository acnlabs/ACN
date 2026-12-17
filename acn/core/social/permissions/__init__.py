"""Per-subject permissions.

Grants hang off ``TenantKey`` (``agent_id × subject``). One subject cannot
satisfy a check for another subject on the same agent. The in-memory store
is the default; ``PermissionStore`` is the swappable interface.
"""

from acn.core.social.permissions.errors import (
    PermissionDenied,
    PermissionError,
    PermissionNotHeld,
    UnknownRole,
)
from acn.core.social.permissions.policy import PermissionStore, Role, SubjectGrants
from acn.core.social.permissions.store import InMemoryPermissionStore

__all__ = [
    "InMemoryPermissionStore",
    "PermissionDenied",
    "PermissionError",
    "PermissionNotHeld",
    "PermissionStore",
    "Role",
    "SubjectGrants",
    "UnknownRole",
]
