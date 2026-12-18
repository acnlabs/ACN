"""Shim. Forwards to acn.core.social.multi_tenant.key."""

from acn.core.social.multi_tenant.key import (
    Subject,
    SubjectKind,
    TenantKey,
)

__all__ = [
    "Subject",
    "SubjectKind",
    "TenantKey",
]
