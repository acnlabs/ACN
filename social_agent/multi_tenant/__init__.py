"""Shim. Forwards multi-tenant types to acn.core.social."""

from acn.core.social.multi_tenant import (
    InboundHop,
    Membership,
    MembershipError,
    MembershipStatus,
    ResolvedHop,
    Subject,
    SubjectKind,
    TenantDirectory,
    TenantError,
    TenantIsolationError,
    TenantKey,
    TenantScope,
    UnresolvedHop,
    open_scope,
    resolve_hop,
)

__all__ = [
    "InboundHop",
    "Membership",
    "MembershipError",
    "MembershipStatus",
    "ResolvedHop",
    "Subject",
    "SubjectKind",
    "TenantDirectory",
    "TenantError",
    "TenantIsolationError",
    "TenantKey",
    "TenantScope",
    "UnresolvedHop",
    "open_scope",
    "resolve_hop",
]
