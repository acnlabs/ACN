"""SQLite backend. One file holds registrations, memory, and grants."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from acn.core.social.memory.record import MemoryEntry, MemoryKind
from acn.core.social.multi_tenant.key import Subject, SubjectKind, TenantKey
from acn.core.social.multi_tenant.lifecycle import Membership, MembershipStatus
from acn.core.social.permissions.policy import Role, SubjectGrants


def _dump(values: frozenset[str]) -> str:
    return json.dumps(sorted(values))


def _load(raw: str) -> frozenset[str]:
    loaded = json.loads(raw)
    return frozenset(str(item) for item in loaded)


def _key(agent_id: str, kind: str, subject_id: str) -> TenantKey:
    if kind == SubjectKind.HUMAN:
        subject = Subject.human(subject_id)
    else:
        subject = Subject.agent(subject_id)
    return TenantKey(agent_id=agent_id, subject=subject)


class SqliteSocialAgentStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._create()

    def _create(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memberships (
                agent_id TEXT NOT NULL,
                subject_kind TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                status TEXT NOT NULL,
                chat_ids TEXT NOT NULL,
                PRIMARY KEY (agent_id, subject_kind, subject_id)
            );
            CREATE TABLE IF NOT EXISTS memory_entries (
                entry_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                subject_kind TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                position INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS roles (
                agent_id TEXT NOT NULL,
                name TEXT NOT NULL,
                capabilities TEXT NOT NULL,
                PRIMARY KEY (agent_id, name)
            );
            CREATE TABLE IF NOT EXISTS landlords (
                agent_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS grants (
                agent_id TEXT NOT NULL,
                subject_kind TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                roles TEXT NOT NULL,
                capabilities TEXT NOT NULL,
                PRIMARY KEY (agent_id, subject_kind, subject_id)
            );
            """
        )
        self._conn.commit()

    def get_membership(self, key: TenantKey) -> Membership | None:
        row = self._conn.execute(
            """
            SELECT status, chat_ids FROM memberships
            WHERE agent_id = ? AND subject_kind = ? AND subject_id = ?
            """,
            (key.agent_id, key.subject.kind.value, key.subject.id),
        ).fetchone()
        if row is None:
            return None
        return Membership(
            key=key,
            status=MembershipStatus(row[0]),
            chat_ids=_load(row[1]),
        )

    def put_membership(self, membership: Membership) -> None:
        key = membership.key
        self._conn.execute(
            """
            INSERT INTO memberships (agent_id, subject_kind, subject_id, status, chat_ids)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (agent_id, subject_kind, subject_id) DO UPDATE SET
                status = excluded.status,
                chat_ids = excluded.chat_ids
            """,
            (
                key.agent_id,
                key.subject.kind.value,
                key.subject.id,
                membership.status.value,
                _dump(membership.chat_ids),
            ),
        )
        self._conn.commit()

    def get_memory(self, key: TenantKey) -> tuple[MemoryEntry, ...]:
        rows = self._conn.execute(
            """
            SELECT entry_id, kind, content, created_at FROM memory_entries
            WHERE agent_id = ? AND subject_kind = ? AND subject_id = ?
            ORDER BY position
            """,
            (key.agent_id, key.subject.kind.value, key.subject.id),
        ).fetchall()
        return tuple(
            MemoryEntry(
                entry_id=row[0],
                key=key,
                kind=MemoryKind(row[1]),
                content=row[2],
                created_at=datetime.fromisoformat(row[3]),
            )
            for row in rows
        )

    def put_memory(self, key: TenantKey, entries: tuple[MemoryEntry, ...]) -> None:
        kind = key.subject.kind.value
        with self._conn:
            self._conn.execute(
                """
                DELETE FROM memory_entries
                WHERE agent_id = ? AND subject_kind = ? AND subject_id = ?
                """,
                (key.agent_id, kind, key.subject.id),
            )
            self._conn.executemany(
                """
                INSERT INTO memory_entries (
                    entry_id, agent_id, subject_kind, subject_id,
                    kind, content, created_at, position
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        entry.entry_id,
                        key.agent_id,
                        kind,
                        key.subject.id,
                        entry.kind.value,
                        entry.content,
                        entry.created_at.isoformat(),
                        index,
                    )
                    for index, entry in enumerate(entries)
                ],
            )

    def get_role(self, agent_id: str, name: str) -> Role | None:
        row = self._conn.execute(
            "SELECT capabilities FROM roles WHERE agent_id = ? AND name = ?",
            (agent_id, name),
        ).fetchone()
        if row is None:
            return None
        return Role(agent_id=agent_id, name=name, capabilities=_load(row[0]))

    def put_role(self, role: Role) -> None:
        self._conn.execute(
            """
            INSERT INTO roles (agent_id, name, capabilities) VALUES (?, ?, ?)
            ON CONFLICT (agent_id, name) DO UPDATE SET capabilities = excluded.capabilities
            """,
            (role.agent_id, role.name, _dump(role.capabilities)),
        )
        self._conn.commit()

    def get_grants(self, key: TenantKey) -> SubjectGrants | None:
        row = self._conn.execute(
            """
            SELECT roles, capabilities FROM grants
            WHERE agent_id = ? AND subject_kind = ? AND subject_id = ?
            """,
            (key.agent_id, key.subject.kind.value, key.subject.id),
        ).fetchone()
        if row is None:
            return None
        return SubjectGrants(key=key, roles=_load(row[0]), capabilities=_load(row[1]))

    def put_grants(self, grants: SubjectGrants) -> None:
        key = grants.key
        self._conn.execute(
            """
            INSERT INTO grants (agent_id, subject_kind, subject_id, roles, capabilities)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (agent_id, subject_kind, subject_id) DO UPDATE SET
                roles = excluded.roles,
                capabilities = excluded.capabilities
            """,
            (
                key.agent_id,
                key.subject.kind.value,
                key.subject.id,
                _dump(grants.roles),
                _dump(grants.capabilities),
            ),
        )
        self._conn.commit()

    def put_landlord(self, agent_id: str) -> None:
        self._conn.execute(
            "INSERT INTO landlords (agent_id) VALUES (?) ON CONFLICT (agent_id) DO NOTHING",
            (agent_id,),
        )
        self._conn.commit()

    def has_landlord(self, agent_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM landlords WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        return row is not None

    def close(self) -> None:
        self._conn.close()
