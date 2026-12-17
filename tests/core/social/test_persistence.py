"""SQLite keeps membership, a fact, and a role across a reopened store."""

import json
import sqlite3
from uuid import uuid4

import pytest

from acn.core.social.memory import MEMORY_WRITE_ACTION, MemoryKind, MemoryStore
from acn.core.social.multi_tenant import (
    InboundHop,
    MembershipError,
    MembershipStatus,
    TenantDirectory,
    resolve_hop,
)
from acn.core.social.permissions import InMemoryPermissionStore
from acn.core.social.persistence import SqliteSocialAgentStore


def test_restart_keeps_membership_memory_and_role(tmp_path) -> None:
    landlord = str(uuid4())
    key = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")).key
    path = tmp_path / "social.sqlite"
    store = SqliteSocialAgentStore(path)
    directory = TenantDirectory(store)
    permissions = InMemoryPermissionStore(store)
    memory = MemoryStore(permissions, store)
    directory.register_landlord(key.agent_id)
    directory.join(key, chat_id="direct")
    permissions.define_role(landlord, "scribe", {MEMORY_WRITE_ACTION[MemoryKind.FACT]})
    permissions.grant_role(directory, key, "scribe")
    memory.remember(directory, key, "project name is pike", kind=MemoryKind.FACT)
    store.close()

    reopened = SqliteSocialAgentStore(path)
    directory = TenantDirectory(reopened)
    permissions = InMemoryPermissionStore(reopened)
    memory = MemoryStore(permissions, reopened)

    assert directory.landlord_registered(landlord) is True
    membership = directory.require_active(key)
    assert membership.status is MembershipStatus.ACTIVE
    assert membership.chat_ids == frozenset({"direct"})
    assert [row.content for row in memory.recall(directory, key)] == ["project name is pike"]
    assert memory.recall(directory, key)[0].kind is MemoryKind.FACT
    assert permissions.check(directory, key, MEMORY_WRITE_ACTION[MemoryKind.FACT]) is True
    memory.remember(directory, key, "still writable")
    assert [row.content for row in memory.recall(directory, key)] == [
        "project name is pike",
        "still writable",
    ]
    reopened.close()

    stale = tmp_path / "old.sqlite"
    conn = sqlite3.connect(stale)
    conn.execute(
        """
        CREATE TABLE memberships (
            agent_id TEXT NOT NULL,
            subject_kind TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            status TEXT NOT NULL,
            chat_ids TEXT NOT NULL,
            PRIMARY KEY (agent_id, subject_kind, subject_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO memberships VALUES (?, 'human', 'alice', 'active', ?)",
        (landlord, json.dumps(["direct"])),
    )
    conn.commit()
    conn.close()
    old = SqliteSocialAgentStore(stale)
    old_directory = TenantDirectory(old)
    try:
        assert old_directory.get(key) is not None
        assert old_directory.landlord_registered(landlord) is False
        with pytest.raises(MembershipError):
            old_directory.join(key, chat_id="direct")
    finally:
        old.close()
