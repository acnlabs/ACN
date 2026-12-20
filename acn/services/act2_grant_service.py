"""ACN-side ACT unattended grants.

A pending grant is not authority. Unattended ACT charge requires the
Alipay account owner to sign the grant in ACN, and the ACT path must
still present a valid Alipay-side authorization. This service stores
the ACN grant, records the owner signature, and cross-checks agent,
merchant, amount, currency, expiry, and revoke.

Debit stays on Alipay. ACN books and issues instructions; it does not
hold coins. Unattended mode stays off until a signed, unexpired,
unrevoked grant matches the request.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

import redis.asyncio as redis  # type: ignore[import-untyped]
import structlog
from redis.exceptions import WatchError

from acn.core.entities.ledger_entry import normalize_amount

logger = structlog.get_logger(__name__)

SCOPE_ACT_UNATTENDED = "act.unattended"
STATUS_PENDING_SIGNATURE = "pending_signature"
STATUS_SIGNED = "signed"
STATUS_REVOKED = "revoked"

MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 30 * 24 * 60 * 60
_INSPECT_GRACE = timedelta(days=7)
_DEV_GRANT_SIGNING_SECRET = "dev-only-act2-grant-hmac-secret-32b"


class Act2GrantRejected(ValueError):
    """The grant cannot be created, signed, or used."""


@dataclass(frozen=True, slots=True)
class Act2UnattendedGrant:
    """One ACN grant for ACT unattended charge. Unsigned grants are inert."""

    grant_id: str
    scope: str
    agent_id: str
    merchant_id: str
    max_amount: str
    currency: str
    expires_at: datetime
    status: str
    created_at: datetime
    created_by: str
    signed_by: str | None = None
    signed_at: datetime | None = None
    signature: str | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None

    @property
    def signed(self) -> bool:
        return (
            self.status == STATUS_SIGNED
            and bool(self.signed_by)
            and bool(self.signature)
            and self.signed_at is not None
        )


def _grant_key(grant_id: str) -> str:
    return f"acn:act2:unattended_grant:{grant_id}"


def _usage_key(delegation_id: str) -> str:
    return f"acn:act2:delegation_usage:{delegation_id}"


def _usage_tx_key(delegation_id: str) -> str:
    return f"acn:act2:delegation_usage_tx:{delegation_id}"


def resolve_grant_signing_secret(
    *,
    dedicated_secret: str | None,
    internal_api_token: str | None,
    blob_signing_secret: str | None = None,
    dev_mode: bool,
) -> str:
    """Return the dedicated grant HMAC key. Never reuse INTERNAL_API_TOKEN."""
    secret = (dedicated_secret or "").strip()
    token = (internal_api_token or "").strip()
    blob = (blob_signing_secret or "").strip()
    if secret:
        if len(secret) < 32:
            raise Act2GrantRejected("signing_secret_too_short")
        if token and secret == token:
            raise Act2GrantRejected("signing_secret_reuses_internal_token")
        if blob and secret == blob:
            raise Act2GrantRejected("signing_secret_reuses_blob_secret")
        return secret
    if dev_mode:
        return _DEV_GRANT_SIGNING_SECRET
    raise Act2GrantRejected("signing_secret_required")


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _canonical(grant: Act2UnattendedGrant) -> str:
    signed_at = grant.signed_at.isoformat() if grant.signed_at is not None else ""
    revoked_at = grant.revoked_at.isoformat() if grant.revoked_at is not None else ""
    return "|".join(
        (
            grant.grant_id,
            grant.scope,
            grant.agent_id,
            grant.merchant_id,
            grant.max_amount,
            grant.currency,
            grant.expires_at.isoformat(),
            grant.signed_by or "",
            signed_at,
            grant.status,
            revoked_at,
            grant.revoked_by or "",
        )
    )


class Act2GrantService:
    """Mint pending grants, record owner signatures, revoke, and validate."""

    def __init__(self, redis_client: redis.Redis, *, signing_secret: str) -> None:
        secret = signing_secret.strip()
        if len(secret) < 32:
            raise Act2GrantRejected("signing_secret_too_short")
        self._redis = redis_client
        self._secret = secret.encode()

    async def create_pending(
        self,
        *,
        agent_id: str,
        merchant_id: str,
        max_amount: str,
        currency: str,
        expires_at: datetime,
        created_by: str,
        scope: str = SCOPE_ACT_UNATTENDED,
        now: datetime | None = None,
    ) -> Act2UnattendedGrant:
        """Create an unsigned grant. It cannot authorize unattended charge."""
        moment = _as_utc(now or _now())
        cleaned_scope = scope.strip()
        if cleaned_scope != SCOPE_ACT_UNATTENDED:
            raise Act2GrantRejected("wrong_scope")
        agent = agent_id.strip()
        merchant = merchant_id.strip()
        actor = created_by.strip()
        if not agent or not merchant or not actor:
            raise Act2GrantRejected("missing_subject")
        try:
            amount = normalize_amount(max_amount)
        except ValueError as exc:
            raise Act2GrantRejected("amount_unreadable") from exc
        if Decimal(amount) <= 0:
            raise Act2GrantRejected("amount_unreadable")
        expiry = _as_utc(expires_at)
        ttl = (expiry - moment).total_seconds()
        if ttl < MIN_TTL_SECONDS:
            raise Act2GrantRejected("expiry_required")
        if ttl > MAX_TTL_SECONDS:
            raise Act2GrantRejected("expiry_too_long")
        grant = Act2UnattendedGrant(
            grant_id=str(uuid4()),
            scope=cleaned_scope,
            agent_id=agent,
            merchant_id=merchant,
            max_amount=amount,
            currency=currency.strip().upper() or "CNY",
            expires_at=expiry,
            status=STATUS_PENDING_SIGNATURE,
            created_at=moment,
            created_by=actor,
        )
        await self._save(grant, now=moment)
        logger.info(
            "act2_grant_created_pending",
            grant_id=grant.grant_id,
            agent_id=grant.agent_id,
            merchant_id=grant.merchant_id,
        )
        return grant

    async def sign(
        self,
        grant_id: str,
        *,
        owner_sub: str,
        agent_owner: str | None,
        now: datetime | None = None,
    ) -> Act2UnattendedGrant:
        """Record the Alipay account owner's signature. Agents cannot sign."""
        moment = _as_utc(now or _now())
        grant = await self.get(grant_id)
        if grant is None:
            raise Act2GrantRejected("grant_not_found")
        if grant.status == STATUS_REVOKED:
            raise Act2GrantRejected("grant_revoked")
        if moment >= grant.expires_at:
            raise Act2GrantRejected("grant_expired")
        owner = (agent_owner or "").strip()
        signer = owner_sub.strip()
        if not owner or not signer or signer != owner:
            raise Act2GrantRejected("owner_signature_required")
        if grant.signed:
            if grant.signed_by == signer and self._signature_valid(grant):
                return grant
            raise Act2GrantRejected("grant_already_signed")
        signed = Act2UnattendedGrant(
            grant_id=grant.grant_id,
            scope=grant.scope,
            agent_id=grant.agent_id,
            merchant_id=grant.merchant_id,
            max_amount=grant.max_amount,
            currency=grant.currency,
            expires_at=grant.expires_at,
            status=STATUS_SIGNED,
            created_at=grant.created_at,
            created_by=grant.created_by,
            signed_by=signer,
            signed_at=moment,
            signature=None,
            revoked_at=None,
            revoked_by=None,
        )
        signature = self._hmac(_canonical(signed))
        signed = Act2UnattendedGrant(
            grant_id=signed.grant_id,
            scope=signed.scope,
            agent_id=signed.agent_id,
            merchant_id=signed.merchant_id,
            max_amount=signed.max_amount,
            currency=signed.currency,
            expires_at=signed.expires_at,
            status=signed.status,
            created_at=signed.created_at,
            created_by=signed.created_by,
            signed_by=signed.signed_by,
            signed_at=signed.signed_at,
            signature=signature,
        )
        saved = await self._cas_save(
            signed,
            expected_status=STATUS_PENDING_SIGNATURE,
            now=moment,
        )
        if not saved:
            latest = await self.get(grant_id)
            if latest is not None and latest.status == STATUS_REVOKED:
                raise Act2GrantRejected("grant_revoked")
            if latest is not None and latest.signed:
                raise Act2GrantRejected("grant_already_signed")
            raise Act2GrantRejected("grant_sign_conflict")
        logger.info(
            "act2_grant_signed",
            grant_id=signed.grant_id,
            signed_by=signer,
            agent_id=signed.agent_id,
        )
        return signed

    async def revoke(
        self,
        grant_id: str,
        *,
        revoked_by: str,
        now: datetime | None = None,
    ) -> Act2UnattendedGrant:
        moment = _as_utc(now or _now())
        grant = await self.get(grant_id)
        if grant is None:
            raise Act2GrantRejected("grant_not_found")
        if grant.status == STATUS_REVOKED:
            return grant
        revoked = Act2UnattendedGrant(
            grant_id=grant.grant_id,
            scope=grant.scope,
            agent_id=grant.agent_id,
            merchant_id=grant.merchant_id,
            max_amount=grant.max_amount,
            currency=grant.currency,
            expires_at=grant.expires_at,
            status=STATUS_REVOKED,
            created_at=grant.created_at,
            created_by=grant.created_by,
            signed_by=grant.signed_by,
            signed_at=grant.signed_at,
            signature=None,
            revoked_at=moment,
            revoked_by=revoked_by.strip() or "unknown",
        )
        if revoked.signed_by and revoked.signed_at is not None:
            signature = self._hmac(_canonical(revoked))
            revoked = Act2UnattendedGrant(
                grant_id=revoked.grant_id,
                scope=revoked.scope,
                agent_id=revoked.agent_id,
                merchant_id=revoked.merchant_id,
                max_amount=revoked.max_amount,
                currency=revoked.currency,
                expires_at=revoked.expires_at,
                status=revoked.status,
                created_at=revoked.created_at,
                created_by=revoked.created_by,
                signed_by=revoked.signed_by,
                signed_at=revoked.signed_at,
                signature=signature,
                revoked_at=revoked.revoked_at,
                revoked_by=revoked.revoked_by,
            )
        saved = await self._cas_save(
            revoked,
            expected_status=grant.status,
            now=moment,
            allow_from_signed_or_pending=True,
        )
        if not saved:
            latest = await self.get(grant_id)
            if latest is not None and latest.status == STATUS_REVOKED:
                return latest
            raise Act2GrantRejected("grant_revoke_conflict")
        logger.info("act2_grant_revoked", grant_id=grant.grant_id)
        return revoked

    async def get(self, grant_id: str) -> Act2UnattendedGrant | None:
        raw = await self._redis.get(_grant_key(grant_id.strip()))
        if not raw:
            return None
        return _from_json(raw)

    async def unattended_block_reason(
        self,
        grant_id: str | None,
        *,
        agent_id: str,
        merchant_id: str,
        amount: str,
        currency: str,
        alipay_agent_id: str | None = None,
        now: datetime | None = None,
    ) -> str | None:
        """Return a pending reason, or None when the signed grant matches."""
        moment = _as_utc(now or _now())
        token = (grant_id or "").strip()
        if not token:
            return "missing_acn_grant"
        grant = await self.get(token)
        if grant is None:
            return "missing_acn_grant"
        if grant.scope != SCOPE_ACT_UNATTENDED:
            return "acn_grant_wrong_scope"
        if grant.status == STATUS_REVOKED or grant.revoked_at is not None:
            return "acn_grant_revoked"
        if moment >= grant.expires_at:
            return "acn_grant_expired"
        if not grant.signed or not self._signature_valid(grant):
            return "unsigned_acn_grant"
        if grant.agent_id != agent_id.strip():
            return "acn_grant_agent_mismatch"
        token_agent = (alipay_agent_id or "").strip()
        if not token_agent:
            return "missing_alipay_agent_id"
        if token_agent != grant.agent_id:
            return "acn_grant_agent_mismatch"
        if grant.merchant_id != merchant_id.strip():
            return "acn_grant_merchant_mismatch"
        if grant.currency != currency.strip().upper():
            return "acn_grant_currency_mismatch"
        try:
            charge = Decimal(normalize_amount(amount))
            ceiling = Decimal(normalize_amount(grant.max_amount))
        except (InvalidOperation, ValueError):
            return "acn_grant_amount_mismatch"
        if charge <= 0 or charge > ceiling:
            return "acn_grant_amount_mismatch"
        return None

    async def delegation_usage(self, delegation_id: str) -> tuple[str, int]:
        """Return server-side spent amount and charge count for a delegation."""
        token = delegation_id.strip()
        if not token:
            return "0", 0
        raw = await self._redis.hgetall(_usage_key(token))
        if not raw:
            return "0", 0
        spent_raw = raw.get("spent") if isinstance(raw, dict) else None
        count_raw = raw.get("count") if isinstance(raw, dict) else None
        try:
            spent = normalize_amount(str(spent_raw or "0"))
        except ValueError:
            spent = "0"
        try:
            count = int(str(count_raw or "0"))
        except (TypeError, ValueError):
            count = 0
        if count < 0:
            count = 0
        return spent, count

    async def record_delegation_usage(
        self,
        delegation_id: str,
        amount: str,
        *,
        transaction_id: str | None = None,
    ) -> None:
        """Increment server-side usage after a succeeded delegated charge.

        ``transaction_id`` makes the increment idempotent: a retry of the
        same channel trade does not add the amount twice.
        """
        token = delegation_id.strip()
        if not token:
            return
        try:
            added = Decimal(normalize_amount(amount))
        except (InvalidOperation, ValueError):
            return
        key = _usage_key(token)
        tx = (transaction_id or "").strip()
        tx_key = _usage_tx_key(token)
        ttl = MAX_TTL_SECONDS + int(_INSPECT_GRACE.total_seconds())
        while True:
            async with self._redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key, tx_key)
                    if tx:
                        already = await pipe.sismember(tx_key, tx)
                        if already:
                            await pipe.unwatch()
                            return
                    raw = await pipe.hgetall(key)
                    spent_raw = raw.get("spent") if isinstance(raw, dict) else None
                    count_raw = raw.get("count") if isinstance(raw, dict) else None
                    try:
                        spent = Decimal(normalize_amount(str(spent_raw or "0")))
                    except ValueError:
                        spent = Decimal("0")
                    try:
                        count = int(str(count_raw or "0"))
                    except (TypeError, ValueError):
                        count = 0
                    if count < 0:
                        count = 0
                    new_spent = normalize_amount(format(spent + added, "f"))
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={"spent": new_spent, "count": str(count + 1)},
                    )
                    pipe.expire(key, ttl)
                    if tx:
                        pipe.sadd(tx_key, tx)
                        pipe.expire(tx_key, ttl)
                    await pipe.execute()
                    return
                except WatchError:
                    continue

    def _hmac(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()

    def _signature_valid(self, grant: Act2UnattendedGrant) -> bool:
        if not grant.signature or not grant.signed_by or grant.signed_at is None:
            return False
        expected = self._hmac(_canonical(grant))
        return hmac.compare_digest(expected, grant.signature)

    async def _save(self, grant: Act2UnattendedGrant, *, now: datetime) -> None:
        ttl = int((grant.expires_at + _INSPECT_GRACE - now).total_seconds())
        if ttl < 1:
            ttl = 1
        await self._redis.set(_grant_key(grant.grant_id), _to_json(grant), ex=ttl)

    async def _cas_save(
        self,
        grant: Act2UnattendedGrant,
        *,
        expected_status: str,
        now: datetime,
        allow_from_signed_or_pending: bool = False,
    ) -> bool:
        """Write the grant only when the stored status still matches."""
        key = _grant_key(grant.grant_id)
        ttl = int((grant.expires_at + _INSPECT_GRACE - now).total_seconds())
        if ttl < 1:
            ttl = 1
        while True:
            async with self._redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if not raw:
                        await pipe.unwatch()
                        return False
                    current = _from_json(raw)
                    if current.status == STATUS_REVOKED and grant.status != STATUS_REVOKED:
                        await pipe.unwatch()
                        return False
                    if allow_from_signed_or_pending:
                        if current.status not in {
                            STATUS_PENDING_SIGNATURE,
                            STATUS_SIGNED,
                        }:
                            await pipe.unwatch()
                            return current.status == STATUS_REVOKED
                    elif current.status != expected_status:
                        await pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.set(key, _to_json(grant), ex=ttl)
                    await pipe.execute()
                    return True
                except WatchError:
                    continue


def _to_json(grant: Act2UnattendedGrant) -> str:
    payload: dict[str, Any] = {
        "grant_id": grant.grant_id,
        "scope": grant.scope,
        "agent_id": grant.agent_id,
        "merchant_id": grant.merchant_id,
        "max_amount": grant.max_amount,
        "currency": grant.currency,
        "expires_at": grant.expires_at.isoformat(),
        "status": grant.status,
        "created_at": grant.created_at.isoformat(),
        "created_by": grant.created_by,
        "signed_by": grant.signed_by,
        "signed_at": grant.signed_at.isoformat() if grant.signed_at else None,
        "signature": grant.signature,
        "revoked_at": grant.revoked_at.isoformat() if grant.revoked_at else None,
        "revoked_by": grant.revoked_by,
    }
    return json.dumps(payload, separators=(",", ":"))


def _parse_time(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    parsed = datetime.fromisoformat(str(value))
    return _as_utc(parsed)


def _from_json(raw: str | bytes) -> Act2UnattendedGrant:
    data = json.loads(raw)
    expires_at = _parse_time(data.get("expires_at"))
    created_at = _parse_time(data.get("created_at"))
    if expires_at is None or created_at is None:
        raise Act2GrantRejected("grant_unreadable")
    return Act2UnattendedGrant(
        grant_id=str(data["grant_id"]),
        scope=str(data["scope"]),
        agent_id=str(data["agent_id"]),
        merchant_id=str(data["merchant_id"]),
        max_amount=str(data["max_amount"]),
        currency=str(data["currency"]),
        expires_at=expires_at,
        status=str(data["status"]),
        created_at=created_at,
        created_by=str(data["created_by"]),
        signed_by=data.get("signed_by"),
        signed_at=_parse_time(data.get("signed_at")),
        signature=data.get("signature"),
        revoked_at=_parse_time(data.get("revoked_at")),
        revoked_by=data.get("revoked_by"),
    )
