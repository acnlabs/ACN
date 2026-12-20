"""Per-subject memory slices.

Each ``TenantKey`` has its own list. A call reads or writes only the key
it opens. The subject must be an active member; opening the scope checks
that. Leaving blocks access and keeps the slice. Forgetting deletes items.
Writes go through the shared store and do not write the agent record.
A fact write requires ``memory.fact``. An episode write requires
``memory.episode``. Recall does not check those actions.
Remember, forget, and forget-all rewrite the slice in one store step so
a concurrent add cannot restore content that was just cleared.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from acn.core.social.memory.errors import MemoryNotFound
from acn.core.social.memory.record import MemoryEntry, MemoryKind, require_content
from acn.core.social.multi_tenant.isolation import open_scope
from acn.core.social.multi_tenant.key import TenantKey
from acn.core.social.multi_tenant.lifecycle import TenantDirectory
from acn.core.social.permissions.policy import PermissionStore

if TYPE_CHECKING:
    from acn.core.social.persistence.protocol import SocialAgentStore

MEMORY_WRITE_ACTION = {
    MemoryKind.FACT: "memory.fact",
    MemoryKind.EPISODE: "memory.episode",
}


class MemoryStore:
    def __init__(self, permissions: PermissionStore, store: SocialAgentStore | None = None) -> None:
        if store is None:
            from acn.core.social.persistence import default_store

            store = default_store()
        self._permissions = permissions
        self._store = store

    def remember(
        self,
        directory: TenantDirectory,
        key: TenantKey,
        content: str,
        *,
        kind: MemoryKind = MemoryKind.FACT,
    ) -> MemoryEntry:
        active = self._open(directory, key)
        if not isinstance(kind, MemoryKind):
            raise ValueError(f"invalid memory kind: {kind!r}")
        self._permissions.require(directory, active, MEMORY_WRITE_ACTION[kind])
        entry = MemoryEntry(
            entry_id=str(uuid4()),
            key=active,
            kind=kind,
            content=require_content(content),
            created_at=datetime.now(UTC),
        )

        def append(rows: tuple[MemoryEntry, ...]) -> tuple[MemoryEntry, ...]:
            return rows + (entry,)

        self._store.mutate_memory(active, append)
        return entry

    def recall(
        self,
        directory: TenantDirectory,
        key: TenantKey,
        *,
        kind: MemoryKind | None = None,
    ) -> tuple[MemoryEntry, ...]:
        active = self._open(directory, key)
        rows = self._store.get_memory(active)
        if kind is None:
            return rows
        if not isinstance(kind, MemoryKind):
            raise ValueError(f"invalid memory kind: {kind!r}")
        return tuple(entry for entry in rows if entry.kind is kind)

    def forget(self, directory: TenantDirectory, key: TenantKey, entry_id: str) -> None:
        active = self._open(directory, key)

        def drop_one(rows: tuple[MemoryEntry, ...]) -> tuple[MemoryEntry, ...]:
            kept = tuple(entry for entry in rows if entry.entry_id != entry_id)
            if len(kept) == len(rows):
                raise MemoryNotFound(entry_id)
            return kept

        self._store.mutate_memory(active, drop_one)

    def forget_all(self, directory: TenantDirectory, key: TenantKey) -> None:
        active = self._open(directory, key)
        self._store.mutate_memory(active, lambda _rows: ())

    def _open(self, directory: TenantDirectory, key: TenantKey) -> TenantKey:
        scope = open_scope(directory, key)
        scope.allow(key)
        return scope.key
