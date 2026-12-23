"""Map business subnet records onto the gateway in-memory directory.

ACN keeps two subnet directories:

- ``SubnetService`` + repository: durable business store (membership,
  admission policy, nesting).
- ``SubnetManager._subnets``: process-local gateway directory used by
  ``/gateway/connect/{slug}/{agent_id}`` and
  ``/gateway/a2a/{slug}/{agent_id}``.

The gateway directory is a projection of the business store. Conversion
lives here so lifespan hydration and runtime create/delete share one
mapping, including ``security_config`` → ``security_schemes``.
"""

from __future__ import annotations

from typing import Any, Protocol

from ..models import SecurityScheme, SubnetInfo


class GatewaySubnetDirectory(Protocol):
    """Minimal surface ``SubnetService`` needs to keep the gateway in sync."""

    def upsert_business_subnet(self, info: SubnetInfo) -> None:
        """Insert or refresh a subnet in the gateway directory."""

    async def drop_business_subnet(self, slug: str) -> None:
        """Remove a subnet from the gateway directory."""


def _parse_security_schemes(
    raw: dict[str, Any] | None,
) -> dict[str, SecurityScheme] | None:
    """Coerce stored ``security_config`` into gateway ``security_schemes``."""
    if not raw:
        return None
    parsed: dict[str, SecurityScheme] = {}
    for name, scheme in raw.items():
        if isinstance(scheme, SecurityScheme):
            parsed[str(name)] = scheme
        elif isinstance(scheme, dict):
            parsed[str(name)] = SecurityScheme(**scheme)
    return parsed or None


def subnet_entity_to_gateway_info(subnet: Any) -> SubnetInfo:
    """Project a business ``Subnet`` entity into gateway ``SubnetInfo``.

    ``SubnetInfo`` has no ``is_private`` / ``security_config`` fields.
    Passing those kwargs is silently dropped by Pydantic, which made
    every hydrated subnet look public (``security_schemes is None``).
    Map ``security_config`` onto ``security_schemes`` so private
    gateway auth survives restart and runtime sync.
    """
    schemes = _parse_security_schemes(getattr(subnet, "security_config", None))
    owner_kind = getattr(subnet, "owner_kind", "agent") or "agent"
    lifecycle = getattr(subnet, "lifecycle", "persistent") or "persistent"
    subnet_id = getattr(subnet, "id", None) or subnet.slug
    return SubnetInfo(
        slug=subnet.slug,
        id=str(subnet_id),
        name=subnet.name,
        owner=subnet.owner,
        owner_kind=owner_kind,
        description=subnet.description,
        security_schemes=schemes,
        created_at=subnet.created_at,
        metadata=dict(subnet.metadata or {}),
        harness_url=getattr(subnet, "harness_url", None),
        harness_registered=bool(getattr(subnet, "harness_url", None)),
        lifecycle=lifecycle,
        linked_task_id=getattr(subnet, "linked_task_id", None),
    )


def gateway_ws_url(base_url: str, slug: str) -> str:
    """Registered WebSocket ingress, with ``{agent_id}`` as a placeholder."""
    return f"{base_url.rstrip('/')}/gateway/connect/{slug}/{{agent_id}}"


def gateway_a2a_url(base_url: str, slug: str) -> str:
    """Registered A2A ingress, with ``{agent_id}`` as a placeholder."""
    return f"{base_url.rstrip('/')}/gateway/a2a/{slug}/{{agent_id}}"
