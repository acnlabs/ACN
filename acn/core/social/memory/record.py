"""One memory item on a single ``TenantKey``.

``fact`` is stable cognition about this subject. ``episode`` is one
remembered event. Neither is a chat transcript.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from acn.core.social.multi_tenant.key import TenantKey


class MemoryKind(StrEnum):
    FACT = "fact"
    EPISODE = "episode"


def require_content(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("content must be a string")
    text = value.strip()
    if not text:
        raise ValueError("content cannot be empty")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise ValueError("content contains control characters")
    return text


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    entry_id: str
    key: TenantKey
    kind: MemoryKind
    content: str
    created_at: datetime
