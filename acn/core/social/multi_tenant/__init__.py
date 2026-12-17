"""Multi-tenant submodule.

Isolation key, hop resolution, in-memory join/leave, and scope checks.
Does not persist the agent record, store transcripts, or register routes.
"""

from acn.core.social.multi_tenant.errors import (
    MembershipError,
    TenantError,
    TenantIsolationError,
    UnresolvedHop,
)
from acn.core.social.multi_tenant.isolation import TenantScope, open_scope
from acn.core.social.multi_tenant.key import Subject, SubjectKind, TenantKey
from acn.core.social.multi_tenant.lifecycle import Membership, MembershipStatus, TenantDirectory
from acn.core.social.multi_tenant.resolve import InboundHop, ResolvedHop, resolve_hop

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
