"""Errors for tenant resolution, membership, and isolation."""


class TenantError(Exception):
    """Base error for the multi-tenant module."""


class UnresolvedHop(TenantError):
    """An inbound hop did not identify exactly one subject."""


class MembershipError(TenantError):
    """Join or leave was not valid for this agent and subject."""


class TenantIsolationError(TenantError):
    """A hop tried to use another subject's slice."""

    def __init__(self, active: object, requested: object) -> None:
        self.active = active
        self.requested = requested
        super().__init__("tenant slice is isolated to the active subject")
