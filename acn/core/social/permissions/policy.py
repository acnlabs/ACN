"""Swappable permission store.

Grants hang off ``TenantKey``. A replacement store implements this
protocol. Human invite-to-chat stays in the gateway; this store answers
whether one subject may take one action on one agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from uuid import UUID

from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import TenantDirectory


def require_name(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field_name} cannot be empty")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError(f"{field_name} contains control characters")
    return text


def require_agent_id(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("agent_id must be a string")
    text = value.strip()
    if not text:
        raise ValueError("agent_id cannot be empty")
    try:
        parsed = UUID(text)
    except ValueError as exc:
        raise ValueError("agent_id must be an existing ACN agent UUID") from exc
    return str(parsed)


@dataclass(frozen=True, slots=True)
class Role:
    """A capability bundle belonging to one landlord agent."""

    agent_id: str
    name: str
    capabilities: frozenset[str]


@dataclass(frozen=True, slots=True)
class SubjectGrants:
    """Roles and direct capabilities held by one subject on one agent."""

    key: TenantKey
    roles: frozenset[str]
    capabilities: frozenset[str]


@runtime_checkable
class PermissionStore(Protocol):
    def define_role(
        self, agent_id: str, name: str, capabilities: frozenset[str] | set[str] | tuple[str, ...]
    ) -> Role:
        """Register or replace a bundle for this landlord. Grants store the role name."""

    def grant_role(self, directory: TenantDirectory, key: TenantKey, role: str) -> SubjectGrants:
        """Give this active subject a role."""

    def grant_capability(
        self, directory: TenantDirectory, key: TenantKey, capability: str
    ) -> SubjectGrants:
        """Give this active subject one capability directly."""

    def revoke_role(self, directory: TenantDirectory, key: TenantKey, role: str) -> SubjectGrants:
        """Take a role back. The subject must hold it."""

    def revoke_capability(
        self, directory: TenantDirectory, key: TenantKey, capability: str
    ) -> SubjectGrants:
        """Take a direct capability back. The subject must hold it."""

    def check(self, directory: TenantDirectory, key: TenantKey, action: str) -> bool:
        """True when this active subject holds the action. Inactive subjects error."""

    def require(self, directory: TenantDirectory, key: TenantKey, action: str) -> None:
        """Raise when ``check`` is false."""
