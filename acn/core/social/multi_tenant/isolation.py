"""Fail closed when a hop touches another subject's slice."""

from __future__ import annotations

from dataclasses import dataclass

from acn.core.social.multi_tenant.errors import TenantIsolationError
from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import TenantDirectory
from acn.core.social.multi_tenant.resolve import require_chat_id


@dataclass(frozen=True, slots=True)
class TenantScope:
    """The only subject this hop may read or write."""

    key: TenantKey
    chat_ids: frozenset[str]

    def allow(self, requested: TenantKey) -> None:
        if requested != self.key:
            raise TenantIsolationError(self.key, requested)

    def allow_chat(self, chat_id: str) -> None:
        room = require_chat_id(chat_id)
        if room not in self.chat_ids:
            raise TenantIsolationError(self.key, room)


def open_scope(directory: TenantDirectory, key: TenantKey) -> TenantScope:
    row = directory.require_active(key)
    return TenantScope(key=row.key, chat_ids=row.chat_ids)
