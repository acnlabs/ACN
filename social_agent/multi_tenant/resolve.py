"""Shim. Forwards to acn.core.social.multi_tenant.resolve."""

from acn.core.social.multi_tenant.resolve import (
    InboundHop,
    ResolvedHop,
    require_chat_id,
    resolve_hop,
)

__all__ = [
    "InboundHop",
    "ResolvedHop",
    "resolve_hop",
    "require_chat_id",
]
