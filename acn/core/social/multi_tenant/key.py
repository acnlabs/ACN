"""Isolation key: one landlord agent times one subject.

``agent_id`` is the existing ACN agent UUID string (``str(uuid4())`` at
registration). This model does not add a tenant flag or a social-agent
flag. Those are not attributes of the agent record. A social agent is
an ``agent_id`` that has rows under this key in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class SubjectKind(StrEnum):
    """Who the slice belongs to."""

    HUMAN = "human"
    AGENT = "agent"


def _require_agent_uuid(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field_name} cannot be empty")
    try:
        parsed = UUID(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an existing ACN agent UUID") from exc
    return str(parsed)


def _require_user_id(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("user_id must be a string")
    text = value.strip()
    if not text:
        raise ValueError("user_id cannot be empty")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("user_id contains control characters")
    return text


@dataclass(frozen=True, slots=True)
class Subject:
    """One tenant.

    ``kind=human`` stores a ``user_id``. ``kind=agent`` stores the other
    party's existing ACN ``agent_id``. Both sides use this same model.
    """

    kind: SubjectKind
    id: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SubjectKind):
            raise ValueError(f"invalid subject kind: {self.kind!r}")
        if self.kind is SubjectKind.HUMAN:
            normalized = _require_user_id(self.id)
        else:
            normalized = _require_agent_uuid(self.id, "subject.id")
        object.__setattr__(self, "id", normalized)

    @classmethod
    def human(cls, user_id: str) -> Subject:
        return cls(kind=SubjectKind.HUMAN, id=user_id)

    @classmethod
    def agent(cls, agent_id: str) -> Subject:
        return cls(kind=SubjectKind.AGENT, id=agent_id)


@dataclass(frozen=True, slots=True)
class TenantKey:
    """``agent_id × subject``.

    ``agent_id`` is the landlord: this social agent. ``subject`` is the
    tenant. Memory and permission slices hang off this key later. Session
    transcripts stay in their existing ledgers.
    """

    agent_id: str
    subject: Subject

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_id", _require_agent_uuid(self.agent_id, "agent_id"))
        if not isinstance(self.subject, Subject):
            raise TypeError("subject must be a Subject")
