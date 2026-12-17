"""Shim. Forwards to acn.core.social.multi_tenant.isolation."""

from acn.core.social.multi_tenant.isolation import (
    TenantScope,
    open_scope,
)

__all__ = [
    "TenantScope",
    "open_scope",
]
