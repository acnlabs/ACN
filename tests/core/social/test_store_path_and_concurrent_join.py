"""Social store path from file config, and concurrent join chat ids."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from uuid import uuid4

from acn.config import Settings
from acn.core.social.multi_tenant import InboundHop, TenantDirectory, resolve_hop
from acn.core.social.persistence import (
    SqliteSocialAgentStore,
    network_store,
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


def test_relative_file_path_opens_as_absolute_database(monkeypatch, tmp_path):
    work = tmp_path / "app"
    work.mkdir()
    database = work / "data" / "social.sqlite"
    (work / ".env").write_text("SOCIAL_STORE_PATH=./data/social.sqlite\n")
    monkeypatch.delenv("SOCIAL_STORE_PATH", raising=False)
    monkeypatch.chdir(work)
    # Read this directory's .env without dropping the process Settings
    # singleton. Clearing that cache leaves route modules on the old
    # object while later tests patch a new one, which re-enables dev_mode.
    configured = Settings()
    monkeypatch.setattr("acn.config.get_settings", lambda: configured)
    reset_network_store()
    try:
        opened = network_store_path()
        assert opened.is_absolute()
        assert opened == database.resolve()
        network_store()
        assert opened.is_file()
    finally:
        reset_network_store()


def test_file_only_path_opens_when_default_directory_is_not_writable(tmp_path):
    database = tmp_path / "ledger" / "social.sqlite"
    work = tmp_path / "command"
    work.mkdir()
    (work / ".env").write_text(f"SOCIAL_STORE_PATH={database}\n")
    work.chmod(0o555)
    script = Path("skills/acn/scripts/social_entry.py").resolve()
    env = os.environ.copy()
    env.pop("SOCIAL_STORE_PATH", None)
    env["DEV_MODE"] = "true"
    env["HOST"] = "127.0.0.1"
    env["INTERNAL_API_TOKEN"] = "test-internal-token-must-be-at-least-32-characters-long"
    env["ACT2_GRANT_SIGNING_SECRET"] = "test-act2-grant-signing-secret-must-be-32ch"
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "define-role",
                "--agent-id",
                str(uuid4()),
                "--name",
                "member",
                "--capabilities",
                "read",
            ],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        work.chmod(0o755)
    assert result.returncode == 0, result.stderr + result.stdout
    assert database.is_file()
    assert not (work / "data").exists()


def test_compose_persists_absolute_social_database():
    network = Path("docker-compose.network.yml").read_text()
    compose = Path("docker-compose.yml").read_text()
    docker = Path("Dockerfile").read_text()
    for text in (network, compose):
        assert "SOCIAL_STORE_PATH: /app/data/social.sqlite" in text
        assert "./data:/app/data" in text
    assert "mkdir -p /app/data" in docker


def test_concurrent_join_keeps_existing_sessions(tmp_path, monkeypatch):
    landlord = str(uuid4())
    key = resolve_hop(
        InboundHop(agent_id=landlord, from_user="alice", chat_id="origin")
    ).key
    path = tmp_path / "join.sqlite"
    seed = SqliteSocialAgentStore(path)
    directory = TenantDirectory(seed)
    directory.register_landlord(landlord)
    directory.join(key, chat_id="origin")
    seed.close()

    original_get = SqliteSocialAgentStore.get_membership
    state = {"count": 0}
    cond = threading.Condition()
    release = threading.Event()

    def synchronized_get(self, member_key):
        found = original_get(self, member_key)
        with cond:
            state["count"] += 1
            cond.notify_all()
        if not release.wait(5):
            raise TimeoutError("join readers were not released")
        return found

    monkeypatch.setattr(SqliteSocialAgentStore, "get_membership", synchronized_get)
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
    with cond:
        ready = cond.wait_for(lambda: state["count"] >= 2, timeout=5)
    assert ready, "both joins should read the existing membership before writing"
    release.set()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert errors == []
    check = SqliteSocialAgentStore(path)
    try:
        row = check.get_membership(key)
        assert row is not None
        assert row.chat_ids == frozenset({"origin", "chat-a", "chat-b"})
    finally:
        check.close()
