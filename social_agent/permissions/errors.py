"""Shim. Permission errors live in acn.core.social."""

from acn.core.social.permissions.errors import (
    PermissionDenied,
    PermissionError,
    PermissionNotHeld,
    UnknownRole,
)

__all__ = ["PermissionDenied", "PermissionError", "PermissionNotHeld", "UnknownRole"]
