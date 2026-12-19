"""ACT unattended grants stay pending until the Alipay account owner signs."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from fakeredis import aioredis as fakeredis_async

from acn.services.act2_grant_service import (
    SCOPE_ACT_UNATTENDED,
    Act2GrantRejected,
    Act2GrantService,
    resolve_grant_signing_secret,
)

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_SECRET = "act2-grant-test-secret-must-be-32ch"
_OWNER = "auth0|alipay-owner"


@pytest.fixture
def grants() -> Act2GrantService:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    return Act2GrantService(redis, signing_secret=_SECRET)


async def _pending(grants: Act2GrantService, **overrides: object):
    payload = {
        "agent_id": "buyer-1",
        "merchant_id": "seller-1",
        "max_amount": "100.00",
        "currency": "CNY",
        "expires_at": _NOW + timedelta(days=7),
        "created_by": "internal",
        "now": _NOW,
    }
    payload.update(overrides)
    return await grants.create_pending(**payload)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_create_pending_is_unsigned_and_scoped(grants: Act2GrantService) -> None:
    grant = await _pending(grants)
    assert grant.scope == SCOPE_ACT_UNATTENDED
    assert grant.signed is False
    assert grant.status == "pending_signature"
    reason = await grants.unattended_block_reason(
        grant.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        now=_NOW,
    )
    assert reason == "unsigned_acn_grant"


@pytest.mark.asyncio
async def test_owner_sign_makes_matching_grant_usable(grants: Act2GrantService) -> None:
    pending = await _pending(grants)
    signed = await grants.sign(
        pending.grant_id,
        owner_sub=_OWNER,
        agent_owner=_OWNER,
        now=_NOW,
    )
    assert signed.signed is True
    assert signed.signed_by == _OWNER
    reason = await grants.unattended_block_reason(
        signed.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        alipay_agent_id="buyer-1",
        now=_NOW,
    )
    assert reason is None
    missing_agent = await grants.unattended_block_reason(
        signed.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        now=_NOW,
    )
    assert missing_agent == "missing_alipay_agent_id"


@pytest.mark.asyncio
async def test_non_owner_cannot_sign(grants: Act2GrantService) -> None:
    pending = await _pending(grants)
    with pytest.raises(Act2GrantRejected, match="owner_signature_required"):
        await grants.sign(
            pending.grant_id,
            owner_sub="auth0|someone-else",
            agent_owner=_OWNER,
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_wrong_scope_is_rejected_at_mint(grants: Act2GrantService) -> None:
    with pytest.raises(Act2GrantRejected, match="wrong_scope"):
        await _pending(grants, scope="acp.checkout")


@pytest.mark.asyncio
async def test_expiry_and_revoke_block_unattended(grants: Act2GrantService) -> None:
    pending = await _pending(grants, expires_at=_NOW + timedelta(minutes=2))
    signed = await grants.sign(
        pending.grant_id,
        owner_sub=_OWNER,
        agent_owner=_OWNER,
        now=_NOW,
    )
    expired = await grants.unattended_block_reason(
        signed.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        now=_NOW + timedelta(minutes=3),
    )
    assert expired == "acn_grant_expired"

    live = await _pending(grants)
    live_signed = await grants.sign(
        live.grant_id,
        owner_sub=_OWNER,
        agent_owner=_OWNER,
        now=_NOW,
    )
    await grants.revoke(live_signed.grant_id, revoked_by=_OWNER, now=_NOW)
    revoked = await grants.unattended_block_reason(
        live_signed.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        now=_NOW,
    )
    assert revoked == "acn_grant_revoked"


@pytest.mark.asyncio
async def test_cross_check_mismatches(grants: Act2GrantService) -> None:
    pending = await _pending(grants)
    signed = await grants.sign(
        pending.grant_id,
        owner_sub=_OWNER,
        agent_owner=_OWNER,
        now=_NOW,
    )
    assert (
        await grants.unattended_block_reason(
            signed.grant_id,
            agent_id="buyer-other",
            merchant_id="seller-1",
            amount="25.00",
            currency="CNY",
            alipay_agent_id="buyer-1",
            now=_NOW,
        )
        == "acn_grant_agent_mismatch"
    )
    assert (
        await grants.unattended_block_reason(
            signed.grant_id,
            agent_id="buyer-1",
            merchant_id="seller-other",
            amount="25.00",
            currency="CNY",
            alipay_agent_id="buyer-1",
            now=_NOW,
        )
        == "acn_grant_merchant_mismatch"
    )
    assert (
        await grants.unattended_block_reason(
            signed.grant_id,
            agent_id="buyer-1",
            merchant_id="seller-1",
            amount="250.00",
            currency="CNY",
            alipay_agent_id="buyer-1",
            now=_NOW,
        )
        == "acn_grant_amount_mismatch"
    )
    assert (
        await grants.unattended_block_reason(
            None,
            agent_id="buyer-1",
            merchant_id="seller-1",
            amount="25.00",
            currency="CNY",
            now=_NOW,
        )
        == "missing_acn_grant"
    )


@pytest.mark.asyncio
async def test_revoked_grant_cannot_be_flipped_back_to_signed(
    grants: Act2GrantService,
) -> None:
    pending = await _pending(grants)
    signed = await grants.sign(
        pending.grant_id,
        owner_sub=_OWNER,
        agent_owner=_OWNER,
        now=_NOW,
    )
    await grants.revoke(signed.grant_id, revoked_by=_OWNER, now=_NOW)
    raw = await grants._redis.get(f"acn:act2:unattended_grant:{signed.grant_id}")
    assert raw is not None
    payload = json.loads(raw)
    payload["status"] = "signed"
    payload["revoked_at"] = None
    payload["revoked_by"] = None
    await grants._redis.set(
        f"acn:act2:unattended_grant:{signed.grant_id}",
        json.dumps(payload, separators=(",", ":")),
    )
    reason = await grants.unattended_block_reason(
        signed.grant_id,
        agent_id="buyer-1",
        merchant_id="seller-1",
        amount="25.00",
        currency="CNY",
        alipay_agent_id="buyer-1",
        now=_NOW,
    )
    assert reason == "unsigned_acn_grant"


def test_grant_hmac_secret_does_not_reuse_internal_token() -> None:
    with pytest.raises(Act2GrantRejected, match="signing_secret_reuses_internal_token"):
        resolve_grant_signing_secret(
            dedicated_secret="valid-token-that-is-32-chars-long-or-more",
            internal_api_token="valid-token-that-is-32-chars-long-or-more",
            dev_mode=False,
        )
    with pytest.raises(Act2GrantRejected, match="signing_secret_required"):
        resolve_grant_signing_secret(
            dedicated_secret=None,
            internal_api_token="valid-token-that-is-32-chars-long-or-more",
            dev_mode=False,
        )
    local = resolve_grant_signing_secret(
        dedicated_secret=None,
        internal_api_token="valid-token-that-is-32-chars-long-or-more",
        dev_mode=True,
    )
    assert local != "valid-token-that-is-32-chars-long-or-more"
    assert len(local) >= 32


@pytest.mark.asyncio
async def test_concurrent_delegation_usage_increments_are_not_lost(
    grants: Act2GrantService,
) -> None:
    await asyncio.gather(
        *[grants.record_delegation_usage("dlg-concurrent", "1.00") for _ in range(20)]
    )
    spent, count = await grants.delegation_usage("dlg-concurrent")
    assert count == 20
    assert spent == "20.00"
