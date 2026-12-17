"""Shim. Implementation lives in acn.core.social."""

from acn.core.social import memory, multi_tenant, permissions, persistence

__all__ = ["memory", "multi_tenant", "permissions", "persistence"]
