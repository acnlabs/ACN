#!/usr/bin/env python3
"""Single ACN skill entry for both layers.

Social-module operations (resolve, memory, permissions) call
``acn.core.social``. Network operations (join, discover, message,
invoke, economy) stay on the existing ``acn`` CLI. This script names
them; it does not reimplement the network core.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from acn.core.social.persistence.protocol import SocialAgentStore

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from acn.core.social.memory import MemoryKind, MemoryStore  # noqa: E402
from acn.core.social.multi_tenant import (  # noqa: E402
    InboundHop,
    TenantDirectory,
    TenantError,
    resolve_hop,
)
from acn.core.social.permissions import InMemoryPermissionStore, PermissionError  # noqa: E402
from acn.core.social.persistence import (  # noqa: E402
    SqliteSocialAgentStore,
    network_store,
    network_store_path,
)

CORE_COMMANDS = {
    "join": "acn join",
    "discover": "acn agents list",
    "message": "acn message send",
    "invoke": "acn invoke",
    "economy": "acn wallet",
}


def load_entry() -> dict[str, object]:
    return {
        "skill": "acn",
        "script": "scripts/social_entry.py",
        "layers": ["acn.core.social", "acn_core"],
        "social_commands": [
            "resolve",
            "define-role",
            "grant-role",
            "check",
            "remember",
        ],
        "core_commands": dict(CORE_COMMANDS),
    }


def core_operation(name: str) -> str:
    try:
        return CORE_COMMANDS[name]
    except KeyError as exc:
        known = ", ".join(sorted(CORE_COMMANDS))
        raise ValueError(f"unknown core operation: {name}. known: {known}") from exc


def resolve_subject(
    *,
    agent_id: str,
    from_user: str | None = None,
    chat_id: str | None = None,
    from_agent: str | None = None,
) -> dict[str, str | None]:
    resolved = resolve_hop(
        InboundHop(
            agent_id=agent_id,
            from_user=from_user,
            chat_id=chat_id,
            from_agent=from_agent,
        )
    )
    return {
        "agent_id": resolved.key.agent_id,
        "kind": resolved.key.subject.kind.value,
        "subject_id": resolved.key.subject.id,
        "chat_id": resolved.chat_id,
    }


def _open(store: SocialAgentStore) -> tuple[TenantDirectory, InMemoryPermissionStore]:
    return TenantDirectory(store), InMemoryPermissionStore(store)


@contextmanager
def open_social_store(path: str | None = None) -> Iterator[SocialAgentStore]:
    """Open the shared join ledger, or an explicit SQLite path."""
    if path is None or Path(path) == network_store_path():
        yield network_store()
        return
    store = SqliteSocialAgentStore(path)
    try:
        yield store
    finally:
        store.close()


def define_subject_role(
    store: SocialAgentStore,
    *,
    agent_id: str,
    name: str,
    capabilities: list[str],
) -> dict[str, object]:
    _directory, permissions = _open(store)
    role = permissions.define_role(agent_id, name, capabilities)
    return {
        "agent_id": role.agent_id,
        "name": role.name,
        "capabilities": sorted(role.capabilities),
    }


def grant_subject_role(
    store: SocialAgentStore,
    *,
    agent_id: str,
    role: str,
    from_user: str | None = None,
    chat_id: str | None = None,
    from_agent: str | None = None,
) -> dict[str, object]:
    directory, permissions = _open(store)
    resolved = resolve_hop(
        InboundHop(
            agent_id=agent_id,
            from_user=from_user,
            chat_id=chat_id,
            from_agent=from_agent,
        )
    )
    grants = permissions.grant_role(directory, resolved.key, role)
    return {
        "agent_id": resolved.key.agent_id,
        "subject_id": resolved.key.subject.id,
        "roles": sorted(grants.roles),
        "capabilities": sorted(grants.capabilities),
    }


def check_action(
    store: SocialAgentStore,
    *,
    agent_id: str,
    action: str,
    from_user: str | None = None,
    chat_id: str | None = None,
    from_agent: str | None = None,
) -> dict[str, object]:
    directory, permissions = _open(store)
    resolved = resolve_hop(
        InboundHop(
            agent_id=agent_id,
            from_user=from_user,
            chat_id=chat_id,
            from_agent=from_agent,
        )
    )
    return {
        "action": action,
        "allowed": permissions.check(directory, resolved.key, action),
    }


def write_memory(
    *,
    agent_id: str,
    content: str,
    from_user: str | None = None,
    chat_id: str | None = None,
    from_agent: str | None = None,
    kind: str = MemoryKind.FACT.value,
    store_path: str | None = None,
) -> dict[str, str]:
    """Write one fact or episode on the shared join ledger."""
    with open_social_store(store_path) as store:
        directory = TenantDirectory(store)
        permissions = InMemoryPermissionStore(store)
        memory = MemoryStore(permissions, store)
        resolved = resolve_hop(
            InboundHop(
                agent_id=agent_id,
                from_user=from_user,
                chat_id=chat_id,
                from_agent=from_agent,
            )
        )
        entry = memory.remember(
            directory,
            resolved.key,
            content,
            kind=MemoryKind(kind),
        )
        return {"entry_id": entry.entry_id, "kind": entry.kind.value, "content": entry.content}


def _add_subject_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--store")
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--from-user")
    parser.add_argument("--chat-id")
    parser.add_argument("--from-agent")


def _subject_kwargs(args: argparse.Namespace) -> dict[str, str | None]:
    return {
        "agent_id": args.agent_id,
        "from_user": args.from_user,
        "chat_id": args.chat_id,
        "from_agent": args.from_agent,
    }


def _print(payload: object) -> None:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="social_entry")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("load")

    resolve_parser = sub.add_parser("resolve")
    resolve_parser.add_argument("--agent-id", required=True)
    resolve_parser.add_argument("--from-user")
    resolve_parser.add_argument("--chat-id")
    resolve_parser.add_argument("--from-agent")

    role_parser = sub.add_parser("define-role")
    role_parser.add_argument("--store")
    role_parser.add_argument("--agent-id", required=True)
    role_parser.add_argument("--name", required=True)
    role_parser.add_argument("--capabilities", required=True)

    grant_parser = sub.add_parser("grant-role")
    grant_parser.add_argument("--role", required=True)
    _add_subject_args(grant_parser)

    check_parser = sub.add_parser("check")
    check_parser.add_argument("--action", required=True)
    _add_subject_args(check_parser)

    memory_parser = sub.add_parser("remember")
    memory_parser.add_argument("--store")
    memory_parser.add_argument("--agent-id", required=True)
    memory_parser.add_argument("--content", required=True)
    memory_parser.add_argument("--from-user")
    memory_parser.add_argument("--chat-id")
    memory_parser.add_argument("--from-agent")
    memory_parser.add_argument("--kind", default=MemoryKind.FACT.value)

    core_parser = sub.add_parser("core")
    core_parser.add_argument("name")

    args = parser.parse_args(argv)
    try:
        if args.command == "load":
            _print(load_entry())
        elif args.command == "resolve":
            _print(
                resolve_subject(
                    agent_id=args.agent_id,
                    from_user=args.from_user,
                    chat_id=args.chat_id,
                    from_agent=args.from_agent,
                )
            )
        elif args.command == "define-role":
            names = [part.strip() for part in args.capabilities.split(",") if part.strip()]
            with open_social_store(args.store) as store:
                _print(
                    define_subject_role(
                        store,
                        agent_id=args.agent_id,
                        name=args.name,
                        capabilities=names,
                    )
                )
        elif args.command == "grant-role":
            with open_social_store(args.store) as store:
                _print(grant_subject_role(store, role=args.role, **_subject_kwargs(args)))
        elif args.command == "check":
            with open_social_store(args.store) as store:
                _print(check_action(store, action=args.action, **_subject_kwargs(args)))
        elif args.command == "remember":
            _print(
                write_memory(
                    agent_id=args.agent_id,
                    content=args.content,
                    from_user=args.from_user,
                    chat_id=args.chat_id,
                    from_agent=args.from_agent,
                    kind=args.kind,
                    store_path=args.store,
                )
            )
        elif args.command == "core":
            sys.stdout.write(core_operation(args.name) + "\n")
        else:
            parser.error(f"unknown command: {args.command}")
    except (PermissionError, TenantError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
