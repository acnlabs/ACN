"""Shim. Forwards to acn.core.social.multi_tenant.errors."""

from acn.core.social.multi_tenant.errors import (
    MembershipError,
    TenantError,
    TenantIsolationError,
    UnresolvedHop,
)

__all__ = [
    "MembershipError",
    "TenantError",
    "TenantIsolationError",
    "UnresolvedHop",
]
