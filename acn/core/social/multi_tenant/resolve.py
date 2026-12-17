"""Map one inbound hop onto ``agent_id × subject``.

Human hops use ``from_user`` as ``subject.id``. ``chat_id`` is the gateway
room that holds the transcript. It is not the subject.

Agent hops use ``from_agent`` as the other party's ``agent_id``. When both
identities are present, the speaker is the subject: ``from_user`` wins.
A room alone does not name a subject.
"""

from __future__ import annotations

from dataclasses import dataclass

from acn.core.social.multi_tenant.errors import UnresolvedHop
from acn.core.social.multi_tenant.key import Subject, SubjectKind, TenantKey


def _blank_to_none(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    text = value.strip()
    return text or None


def require_chat_id(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("chat_id must be a string")
    text = value.strip()
    if not text:
        raise ValueError("chat_id cannot be empty")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("chat_id contains control characters")
    return text


@dataclass(frozen=True, slots=True)
class InboundHop:
    """Fields already on a gateway or ACN delivery. This module does not fetch them."""

    agent_id: str
    from_user: str | None = None
    chat_id: str | None = None
    from_agent: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedHop:
    """The tenant key for this hop, plus the gateway room when one was named."""

    key: TenantKey
    chat_id: str | None


def resolve_hop(hop: InboundHop) -> ResolvedHop:
    user_id = _blank_to_none(hop.from_user, "from_user")
    peer_id = _blank_to_none(hop.from_agent, "from_agent")
    room = _blank_to_none(hop.chat_id, "chat_id")

    if user_id is not None:
        if room is None:
            raise UnresolvedHop("human hop requires chat_id")
        key = TenantKey(agent_id=hop.agent_id, subject=Subject.human(user_id))
        return ResolvedHop(key=key, chat_id=require_chat_id(room))

    if peer_id is not None:
        key = TenantKey(agent_id=hop.agent_id, subject=Subject.agent(peer_id))
        if key.subject.kind is SubjectKind.AGENT and key.subject.id == key.agent_id:
            raise UnresolvedHop("from_agent is the landlord, not a subject")
        chat_id = require_chat_id(room) if room is not None else None
        return ResolvedHop(key=key, chat_id=chat_id)

    raise UnresolvedHop("hop needs from_user or from_agent")
