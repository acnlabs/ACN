"""Tenant key: existing agent UUID times a human or agent subject."""

from uuid import uuid4

import pytest

from acn.core.social.multi_tenant import Subject, SubjectKind, TenantKey


def test_human_and_agent_subjects_share_one_key_shape() -> None:
    landlord = str(uuid4())
    other = str(uuid4())

    human_key = TenantKey(agent_id=landlord, subject=Subject.human("user-auth0|abc"))
    agent_key = TenantKey(agent_id=landlord, subject=Subject.agent(other))

    assert human_key.agent_id == landlord
    assert human_key.subject.kind is SubjectKind.HUMAN
    assert human_key.subject.id == "user-auth0|abc"
    assert agent_key.subject.kind is SubjectKind.AGENT
    assert agent_key.subject.id == other
    assert human_key != agent_key


def test_agent_uuid_is_canonical_and_has_no_extra_marks() -> None:
    raw = str(uuid4()).upper()
    key = TenantKey(agent_id=f"  {raw}  ", subject=Subject.agent(raw))

    assert key.agent_id == raw.lower()
    assert key.subject.id == raw.lower()
    assert not hasattr(key, "tenant")
    assert not hasattr(key, "social_agent")


def test_rejects_non_uuid_agent_ids_and_empty_user_ids() -> None:
    with pytest.raises(ValueError):
        TenantKey(agent_id="not-a-uuid", subject=Subject.human("user-1"))
    with pytest.raises(ValueError):
        Subject.agent("tenant-mark")
    with pytest.raises(ValueError):
        Subject.human("   ")
