"""Resolve a hop, join or leave the subject, and keep slices apart."""

from pathlib import Path
from uuid import uuid4

import pytest

from acn.core.social.multi_tenant import (
    InboundHop,
    MembershipError,
    MembershipStatus,
    SubjectKind,
    TenantDirectory,
    TenantIsolationError,
    UnresolvedHop,
    open_scope,
    resolve_hop,
)


def _landlord() -> str:
    return str(uuid4())


def test_module_does_not_import_the_network_package() -> None:
    repo = Path(__file__).resolve().parents[3]
    agent_src = (repo / "acn" / "core" / "entities" / "agent.py").read_text()
    model_src = (
        repo / "acn" / "infrastructure" / "persistence" / "postgres" / "models.py"
    ).read_text()
    assert "TenantKey" not in agent_src
    assert "register_landlord" not in agent_src
    assert "landlord" not in model_src


def test_human_hop_uses_from_user_and_keeps_chat_id_off_the_key() -> None:
    landlord = _landlord()
    resolved = resolve_hop(
        InboundHop(agent_id=landlord, from_user="user-auth0|abc", chat_id="chat-1")
    )

    assert resolved.key.agent_id == landlord
    assert resolved.key.subject.kind is SubjectKind.HUMAN
    assert resolved.key.subject.id == "user-auth0|abc"
    assert resolved.chat_id == "chat-1"


def test_agent_hop_uses_from_agent() -> None:
    landlord = _landlord()
    peer = str(uuid4())
    resolved = resolve_hop(InboundHop(agent_id=landlord, from_agent=peer))

    assert resolved.key.subject.kind is SubjectKind.AGENT
    assert resolved.key.subject.id == peer
    assert resolved.chat_id is None


def test_speaker_wins_when_both_identities_are_present() -> None:
    landlord = _landlord()
    resolved = resolve_hop(
        InboundHop(
            agent_id=landlord,
            from_user="user-1",
            from_agent=str(uuid4()),
            chat_id="chat-9",
        )
    )
    assert resolved.key.subject.kind is SubjectKind.HUMAN
    assert resolved.key.subject.id == "user-1"


def test_room_alone_or_self_agent_does_not_resolve() -> None:
    landlord = _landlord()
    with pytest.raises(UnresolvedHop):
        resolve_hop(InboundHop(agent_id=landlord, chat_id="chat-1"))
    with pytest.raises(UnresolvedHop):
        resolve_hop(InboundHop(agent_id=landlord, from_agent=landlord))
    with pytest.raises(UnresolvedHop):
        resolve_hop(InboundHop(agent_id=landlord, from_user="user-1"))


def test_same_human_keeps_one_key_across_rooms_and_group_mates_stay_separate() -> None:
    landlord = _landlord()
    alice_direct = resolve_hop(
        InboundHop(agent_id=landlord, from_user="alice", chat_id="direct")
    )
    alice_group = resolve_hop(
        InboundHop(agent_id=landlord, from_user="alice", chat_id="group")
    )
    bob_group = resolve_hop(
        InboundHop(agent_id=landlord, from_user="bob", chat_id="group")
    )

    assert alice_direct.key == alice_group.key
    assert alice_group.key != bob_group.key
    assert alice_group.chat_id == bob_group.chat_id == "group"


def test_join_leave_and_rejoin() -> None:
    landlord = _landlord()
    human = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="direct"))
    peer = resolve_hop(InboundHop(agent_id=landlord, from_agent=str(uuid4())))
    directory = TenantDirectory()
    with pytest.raises(MembershipError):
        directory.join(human.key, chat_id=human.chat_id)
    assert directory.landlord_registered(landlord) is False

    directory.register_landlord(human.key.agent_id)
    joined = directory.join(human.key, chat_id=human.chat_id)
    again = directory.join(
        human.key,
        chat_id=resolve_hop(
            InboundHop(agent_id=landlord, from_user="alice", chat_id="group")
        ).chat_id,
    )
    directory.register_landlord(peer.key.agent_id)
    agent_row = directory.join(peer.key)

    assert joined.status is MembershipStatus.ACTIVE
    assert again.chat_ids == frozenset({"direct", "group"})
    assert agent_row.chat_ids == frozenset()

    left = directory.leave(human.key)
    assert left.status is MembershipStatus.LEFT
    assert left.chat_ids == frozenset()
    with pytest.raises(MembershipError):
        directory.leave(human.key)

    directory.register_landlord(human.key.agent_id)
    rejoined = directory.join(human.key, chat_id="direct")
    assert rejoined.status is MembershipStatus.ACTIVE
    assert rejoined.chat_ids == frozenset({"direct"})


def test_scope_rejects_another_subject_and_an_unjoined_room() -> None:
    landlord = _landlord()
    alice = resolve_hop(InboundHop(agent_id=landlord, from_user="alice", chat_id="group"))
    bob = resolve_hop(InboundHop(agent_id=landlord, from_user="bob", chat_id="group"))
    directory = TenantDirectory()
    directory.register_landlord(alice.key.agent_id)
    directory.join(alice.key, chat_id="group")
    directory.register_landlord(bob.key.agent_id)
    directory.join(bob.key, chat_id="group")

    alice_scope = open_scope(directory, alice.key)
    alice_scope.allow(alice.key)
    alice_scope.allow_chat("group")
    with pytest.raises(TenantIsolationError):
        alice_scope.allow(bob.key)
    with pytest.raises(TenantIsolationError):
        alice_scope.allow_chat("direct")

    directory.leave(bob.key)
    with pytest.raises(MembershipError):
        open_scope(directory, bob.key)
