"""SQLite grant and memory updates stay consistent across connections."""

from __future__ import annotations

import threading
from uuid import uuid4

from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryStore
from acn.core.social.multi_tenant import InboundHop, TenantDirectory, resolve_hop
from acn.core.social.permissions import InMemoryPermissionStore
from acn.core.social.persistence import SqliteSocialAgentStore


def _ready_pair(path) -> tuple[SqliteSocialAgentStore, SqliteSocialAgentStore]:
    first = SqliteSocialAgentStore(path)
    second = SqliteSocialAgentStore(path)
    return first, second


def test_concurrent_capability_add_does_not_restore_revocation(tmp_path) -> None:
    landlord = str(uuid4())
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    path = tmp_path / "grants.sqlite"
    seed = SqliteSocialAgentStore(path)
    directory = TenantDirectory(seed)
    permissions = InMemoryPermissionStore(seed)
    directory.register_landlord(landlord)
    directory.join(key, chat_id="direct")
    permissions.grant_capability(directory, key, "keep")
    seed.close()

    for _ in range(40):
        left, right = _ready_pair(path)
        left_dir = TenantDirectory(left)
        right_dir = TenantDirectory(right)
        left_perm = InMemoryPermissionStore(left)
        right_perm = InMemoryPermissionStore(right)
        left_perm.grant_capability(left_dir, key, "keep")
        errors: list[Exception] = []

        def add_other(
            perm: InMemoryPermissionStore = left_perm,
            tenant: TenantDirectory = left_dir,
            bucket: list[Exception] = errors,
        ) -> None:
            try:
                perm.grant_capability(tenant, key, "extra")
            except Exception as exc:  # noqa: BLE001
                bucket.append(exc)

        def revoke_keep(
            perm: InMemoryPermissionStore = right_perm,
            tenant: TenantDirectory = right_dir,
            bucket: list[Exception] = errors,
        ) -> None:
            try:
                perm.revoke_capability(tenant, key, "keep")
            except Exception as exc:  # noqa: BLE001
                bucket.append(exc)

        workers = [
            threading.Thread(target=add_other),
            threading.Thread(target=revoke_keep),
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        left.close()
        right.close()
        assert errors == []
        check = SqliteSocialAgentStore(path)
        try:
            grants = check.get_grants(key)
            assert grants is not None
            assert "keep" not in grants.capabilities
            assert "extra" in grants.capabilities
        finally:
            check.close()
        reset = SqliteSocialAgentStore(path)
        try:
            reset_dir = TenantDirectory(reset)
            reset_perm = InMemoryPermissionStore(reset)
            current = reset.get_grants(key)
            assert current is not None
            if "extra" in current.capabilities:
                reset_perm.revoke_capability(reset_dir, key, "extra")
            reset_perm.grant_capability(reset_dir, key, "keep")
        finally:
            reset.close()


def test_concurrent_memory_add_does_not_restore_cleared_content(tmp_path) -> None:
    landlord = str(uuid4())
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    path = tmp_path / "memory.sqlite"
    seed = SqliteSocialAgentStore(path)
    directory = TenantDirectory(seed)
    permissions = InMemoryPermissionStore(seed)
    memory = MemoryStore(permissions, seed)
    directory.register_landlord(landlord)
    directory.join(key, chat_id="direct")
    permissions.grant_capability(directory, key, MEMORY_WRITE_ACTION[MemoryKind.FACT])
    memory.remember(directory, key, "old fact")
    seed.close()

    for _ in range(40):
        left, right = _ready_pair(path)
        left_dir = TenantDirectory(left)
        right_dir = TenantDirectory(right)
        left_perm = InMemoryPermissionStore(left)
        right_perm = InMemoryPermissionStore(right)
        left_mem = MemoryStore(left_perm, left)
        right_mem = MemoryStore(right_perm, right)
        errors: list[Exception] = []

        def add_fact(
            store: MemoryStore = left_mem,
            tenant: TenantDirectory = left_dir,
            bucket: list[Exception] = errors,
        ) -> None:
            try:
                store.remember(tenant, key, "new fact")
            except Exception as exc:  # noqa: BLE001
                bucket.append(exc)

        def clear_slice(
            store: MemoryStore = right_mem,
            tenant: TenantDirectory = right_dir,
            bucket: list[Exception] = errors,
        ) -> None:
            try:
                store.forget_all(tenant, key)
            except Exception as exc:  # noqa: BLE001
                bucket.append(exc)

        workers = [
            threading.Thread(target=add_fact),
            threading.Thread(target=clear_slice),
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        left.close()
        right.close()
        assert errors == []
        check = SqliteSocialAgentStore(path)
        try:
            contents = [row.content for row in check.get_memory(key)]
            assert "old fact" not in contents
        finally:
            check.close()
        reset = SqliteSocialAgentStore(path)
        try:
            reset_dir = TenantDirectory(reset)
            reset_perm = InMemoryPermissionStore(reset)
            reset_mem = MemoryStore(reset_perm, reset)
            reset_mem.forget_all(reset_dir, key)
            reset_mem.remember(reset_dir, key, "old fact")
        finally:
            reset.close()
