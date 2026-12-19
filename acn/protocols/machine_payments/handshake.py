"""Parse the Machine Payments Protocol HTTP 402 handshake.

Header and field names below are the ones published at:

- Challenge: ``WWW-Authenticate: Payment`` with ``id``, ``realm``,
  ``method``, ``intent``, ``request``
  https://mpp.dev/protocol/challenges
- Credential: ``Authorization: Payment <base64url>`` (or the field
  named by challenge ``header``), JSON ``challenge`` / ``payload`` /
  ``source``
  https://mpp.dev/protocol/credentials
- HTTP binding
  https://mpp.dev/protocol/transports
- Stripe SPT payload ``spt``
  https://mpp.dev/payment-methods/stripe
- Tempo hash payload ``type=hash`` + ``hash``
  https://mpp.dev/protocol/credentials

This parser does not treat a 402 response, a credential, or a
``Payment-Receipt`` as success. Unknown schemes fail closed.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# Payment scheme token from the IETF Payment Auth Scheme draft and mpp.dev.
_PAYMENT_SCHEME = "Payment"
_REQUIRED_CHALLENGE_PARAMS = ("id", "realm", "method", "intent", "request")
_SUPPORTED_METHODS = frozenset({"stripe", "tempo"})
_AUTH_PARAM = re.compile(
    r"([!#$%&'*+\-.^_`|~0-9A-Za-z]+)\s*=\s*"
    r'(?:"((?:\\.|[^"\\])*)"|([^\s,]+))'
)
_CHALLENGE_SPLIT = re.compile(r"(?:^|,\s*)(?=Payment(?:\s|$))", re.IGNORECASE)


class MachinePaymentRejected(ValueError):
    """The HTTP 402 handshake or credential cannot be used."""


@dataclass(frozen=True, slots=True)
class MachinePaymentChallenge:
    """One parsed ``WWW-Authenticate: Payment`` challenge."""

    challenge_id: str
    realm: str
    method: str
    intent: str
    request_b64: str
    request: dict[str, Any]
    expires: str
    header: str | None = None
    opaque: str | None = None
    description: str | None = None
    digest: str | None = None
    raw_params: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class MachinePaymentCredential:
    """One parsed Payment credential. Not a success verdict."""

    challenge_id: str
    method: str
    payload: dict[str, Any]
    source: str | None
    echoed_challenge: dict[str, Any]
    shared_payment_token: str | None = None
    tx_hash: str | None = None


def parse_http_402_challenge(
    *,
    status_code: int,
    headers: Mapping[str, str | Sequence[str]],
) -> tuple[MachinePaymentChallenge, ...]:
    """Parse merchant 402 challenges. Non-402 and unknown schemes fail."""
    if status_code != 402:
        raise MachinePaymentRejected("not_http_402")

    raw_values = _header_values(headers, "WWW-Authenticate")
    if not raw_values:
        raise MachinePaymentRejected("missing_www_authenticate")

    parsed: list[MachinePaymentChallenge] = []
    saw_payment_scheme = False
    for raw in raw_values:
        for piece in _split_challenges(raw):
            scheme, params = _parse_auth_challenge(piece)
            if scheme.lower() != _PAYMENT_SCHEME.lower():
                raise MachinePaymentRejected("unknown_scheme")
            saw_payment_scheme = True
            challenge = _challenge_from_params(params)
            if challenge.method in _SUPPORTED_METHODS:
                parsed.append(challenge)

    if not saw_payment_scheme:
        raise MachinePaymentRejected("unknown_scheme")
    if not parsed:
        raise MachinePaymentRejected("no_usable_method")
    return tuple(parsed)


def parse_payment_credential(
    *,
    headers: Mapping[str, str | Sequence[str]],
    challenges: Sequence[MachinePaymentChallenge],
) -> MachinePaymentCredential:
    """Parse the credential that answers one of ``challenges``."""
    if not challenges:
        raise MachinePaymentRejected("no_usable_method")

    by_id = {item.challenge_id: item for item in challenges}
    advertised = {
        (item.header or "Authorization").strip() or "Authorization"
        for item in challenges
    }
    token = None
    for field_name in advertised:
        values = _header_values(headers, field_name)
        for value in values:
            extracted = _payment_token_from_header(value)
            if extracted is not None:
                token = extracted
                break
        if token is not None:
            break
    if token is None:
        raise MachinePaymentRejected("missing_credential")

    try:
        decoded = json.loads(_b64url_decode(token).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MachinePaymentRejected("malformed_credential") from exc
    if not isinstance(decoded, dict):
        raise MachinePaymentRejected("malformed_credential")

    echoed = decoded.get("challenge")
    payload = decoded.get("payload")
    if not isinstance(echoed, dict) or not isinstance(payload, dict):
        raise MachinePaymentRejected("malformed_credential")

    challenge_id = str(echoed.get("id") or "").strip()
    challenge = by_id.get(challenge_id)
    if challenge is None:
        raise MachinePaymentRejected("challenge_mismatch")
    bind_credential_to_challenge(challenge, echoed)

    method = str(echoed.get("method") or "").strip().lower()
    if method != challenge.method:
        raise MachinePaymentRejected("method_mismatch")

    source_raw = decoded.get("source")
    source = str(source_raw).strip() if source_raw else None
    spt: str | None = None
    tx_hash: str | None = None
    if method == "stripe":
        spt = str(payload.get("spt") or "").strip()
        if not spt.startswith("spt_"):
            raise MachinePaymentRejected("missing_spt")
    elif method == "tempo":
        payload_type = str(payload.get("type") or "").strip().lower()
        tx_hash = str(payload.get("hash") or "").strip()
        if payload_type != "hash" or not tx_hash:
            raise MachinePaymentRejected("missing_stablecoin_proof")
    else:
        raise MachinePaymentRejected("no_usable_credential")

    return MachinePaymentCredential(
        challenge_id=challenge_id,
        method=method,
        payload=payload,
        source=source,
        echoed_challenge=echoed,
        shared_payment_token=spt,
        tx_hash=tx_hash,
    )


def challenge_offers_usable_credential(
    challenges: Sequence[MachinePaymentChallenge],
) -> bool:
    """True when the 402 offered Stripe SPT and/or Tempo stablecoin."""
    return any(item.method in _SUPPORTED_METHODS for item in challenges)


def bind_credential_to_challenge(
    challenge: MachinePaymentChallenge,
    echoed: Mapping[str, Any],
) -> None:
    """Reject a credential whose echoed challenge does not match the 402."""
    _require_echo(echoed, "id", challenge.challenge_id, "challenge_mismatch")
    _require_echo(echoed, "realm", challenge.realm, "realm_mismatch")
    echoed_method = str(echoed.get("method") or "").strip().lower()
    if echoed_method != challenge.method:
        raise MachinePaymentRejected("method_mismatch")
    echoed_intent = str(echoed.get("intent") or "").strip().lower()
    if echoed_intent != challenge.intent:
        raise MachinePaymentRejected("intent_mismatch")
    _require_echo(echoed, "request", challenge.request_b64, "request_mismatch")
    _require_optional_echo(echoed, "expires", challenge.expires, "expires_mismatch")
    _require_optional_echo(echoed, "opaque", challenge.opaque, "opaque_mismatch")
    _require_optional_echo(echoed, "digest", challenge.digest, "digest_mismatch")
    if challenge.header:
        _require_echo(echoed, "header", challenge.header, "header_mismatch")
    elif str(echoed.get("header") or "").strip():
        raise MachinePaymentRejected("header_mismatch")


def challenge_is_expired(
    challenge: MachinePaymentChallenge,
    *,
    now: datetime,
) -> bool:
    """True when ``now`` is at or past ``expires``. Missing expires is expired."""
    raw = (challenge.expires or "").strip()
    if not raw:
        return True
    expiry = _parse_expires(raw)
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return moment >= expiry


def _require_echo(
    echoed: Mapping[str, Any],
    name: str,
    expected: str,
    reason: str,
) -> None:
    actual = str(echoed.get(name) or "").strip()
    if actual != expected.strip():
        raise MachinePaymentRejected(reason)


def _require_optional_echo(
    echoed: Mapping[str, Any],
    name: str,
    expected: str | None,
    reason: str,
) -> None:
    actual = str(echoed.get(name) or "").strip()
    wanted = (expected or "").strip()
    if actual != wanted:
        raise MachinePaymentRejected(reason)


def _parse_expires(raw: str) -> datetime:
    candidate = raw.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise MachinePaymentRejected("expires_unreadable") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _header_values(
    headers: Mapping[str, str | Sequence[str]],
    name: str,
) -> list[str]:
    target = name.lower()
    found: list[str] = []
    for key, value in headers.items():
        if key.lower() != target:
            continue
        if isinstance(value, str):
            if value.strip():
                found.append(value)
            continue
        for item in value:
            if str(item).strip():
                found.append(str(item))
    return found


def _split_challenges(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    parts = [part.strip() for part in _CHALLENGE_SPLIT.split(text) if part.strip()]
    return parts or [text]


def _parse_auth_challenge(raw: str) -> tuple[str, dict[str, str]]:
    text = raw.strip()
    if not text:
        raise MachinePaymentRejected("malformed_challenge")
    scheme, _, rest = text.partition(" ")
    if not scheme:
        raise MachinePaymentRejected("malformed_challenge")
    params: dict[str, str] = {}
    for match in _AUTH_PARAM.finditer(rest):
        key = match.group(1).lower()
        quoted = match.group(2)
        token = match.group(3)
        value = quoted if quoted is not None else (token or "")
        params[key] = value.replace(r"\"", '"')
    return scheme, params


def _challenge_from_params(params: Mapping[str, str]) -> MachinePaymentChallenge:
    missing = [name for name in _REQUIRED_CHALLENGE_PARAMS if not params.get(name)]
    if missing:
        raise MachinePaymentRejected("missing_challenge_param")
    expires = (params.get("expires") or "").strip()
    if not expires:
        raise MachinePaymentRejected("missing_expires")
    method = params["method"].strip().lower()
    request = _decode_request(params["request"])
    header = (params.get("header") or "").strip() or None
    return MachinePaymentChallenge(
        challenge_id=params["id"].strip(),
        realm=params["realm"].strip(),
        method=method,
        intent=params["intent"].strip().lower(),
        request_b64=params["request"].strip(),
        request=request,
        expires=expires,
        header=header,
        opaque=(params.get("opaque") or "").strip() or None,
        description=(params.get("description") or "").strip() or None,
        digest=(params.get("digest") or "").strip() or None,
        raw_params=dict(params),
    )


def _decode_request(raw: str) -> dict[str, Any]:
    try:
        decoded = json.loads(_b64url_decode(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MachinePaymentRejected("malformed_request") from exc
    if not isinstance(decoded, dict):
        raise MachinePaymentRejected("malformed_request")
    return decoded


def _payment_token_from_header(value: str) -> str | None:
    text = value.strip()
    scheme, _, rest = text.partition(" ")
    if scheme.lower() != _PAYMENT_SCHEME.lower():
        return None
    token = rest.strip()
    return token or None


def _b64url_decode(value: str) -> bytes:
    padded = value.strip() + "=" * (-len(value.strip()) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise MachinePaymentRejected("malformed_base64url") from exc
