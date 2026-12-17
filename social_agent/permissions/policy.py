"""Shim. The permission policy lives in acn.core.social."""

from acn.core.social.permissions.policy import (
    PermissionStore,
    Role,
    SubjectGrants,
    require_agent_id,
    require_name,
)

__all__ = [
    "PermissionStore",
    "Role",
    "SubjectGrants",
    "require_agent_id",
    "require_name",
]
