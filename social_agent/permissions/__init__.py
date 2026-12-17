"""Shim. Forwards permissions to acn.core.social."""

from acn.core.social.permissions import (
    InMemoryPermissionStore,
    PermissionDenied,
    PermissionError,
    PermissionNotHeld,
    PermissionStore,
    Role,
    SubjectGrants,
    UnknownRole,
)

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
