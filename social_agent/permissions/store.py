"""Shim. The permission store lives in acn.core.social."""

from acn.core.social.permissions.store import InMemoryPermissionStore

__all__ = ["InMemoryPermissionStore"]
