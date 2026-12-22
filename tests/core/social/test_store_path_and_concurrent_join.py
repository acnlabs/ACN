"""Social store path, compose storage, and concurrent join chat ids."""

from __future__ import annotations

import threading
from pathlib import Path
from uuid import uuid4

from acn.core.social.multi_tenant import InboundHop, TenantDirectory, resolve_hop
from acn.core.social.persistence import (
    SqliteSocialAgentStore,
    network_store_path,
    reset_network_store,
)


def test_network_store_path_honors_configured_setting(monkeypatch, tmp_path):
    configured = tmp_path / "configured.sqlite"
    monkeypatch.delenv("SOCIAL_STORE_PATH", raising=False)
    monkeypatch.setattr(
        "acn.config.get_settings",
        lambda: type("S", (), {"social_store_path": str(configured)})(),
    )
    reset_network_store()
    assert network_store_path() == configured


def test_compose_and_runtime_keep_social_sqlite():
    compose = Path("docker-compose.yml").read_text()
    network = Path("docker-compose.network.yml").read_text()
    docker = Path("Dockerfile").read_text()
    assert "SOCIAL_STORE_PATH" in compose
    assert "SOCIAL_STORE_PATH" in network
    assert "/app/data" in compose or "social.sqlite" in compose
    assert "data" in docker


def test_concurrent_join_keeps_both_chat_ids(tmp_path):
    landlord = str(uuid4())
    key = resolve_hop(
        InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")
    ).key
    path = tmp_path / "join.sqlite"
    seed = SqliteSocialAgentStore(path)
    TenantDirectory(seed).register_landlord(landlord)
    seed.close()

    errors: list[Exception] = []

    def join_chat(chat_id: str) -> None:
        store = SqliteSocialAgentStore(path)
        try:
            TenantDirectory(store).join(key, chat_id=chat_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    workers = [
        threading.Thread(target=join_chat, args=("chat-a",)),
        threading.Thread(target=join_chat, args=("chat-b",)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert errors == []
    check = SqliteSocialAgentStore(path)
    try:
        row = check.get_membership(key)
        assert row is not None
        assert row.chat_ids == frozenset({"chat-a", "chat-b"})
    finally:
        check.close()
