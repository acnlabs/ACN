"""Parse an ACT 2.0 payment token / delegated authorization.

The agent-facing object never carries a raw Alipay account, card PAN,
or login secret. Unknown authorization levels fail closed.

Published field names used here, not invented as IIFAA's spec:

ACT 2.0 / IIFAA (https://www.act-protocol.com/documentation/delegation
and https://www.act-protocol.com/documentation/payment):
- ``delegation_id``, ``delegation_mode`` (``SPECIFIED`` / ``BOUNDED``)
- ``validity_start_time``, ``validity_end_time``
- ``max_total_amount``, ``currency``, ``agent_id``
- ``ext.commerce.max_single_amount``
- scenario levels L1 / L2 / L3
- IAC lifecycle ``Active`` / ``Suspended`` / ``Revoked`` / ``Expired``
- A402 ``payment_proof``, ``trade_no``, ``out_trade_no``, ``amount``

Alipay AI Pay delegation docs (https://aipay.alipay.com/docs/agent-pay/delegation-pay.html),
not the IIFAA IAC table:
- ``times_limit``, ``agreement_no``

``authorization_level`` is the architecture's L1/L2/L3 label. The
published IAC payload table does not name that JSON key; when it is
absent the level is derived from ``delegation_mode`` or from L1
instant-pay (no IAC).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from acn.core.entities.ledger_entry import normalize_amount

LEVEL_L1 = "L1"
LEVEL_L2 = "L2"
LEVEL_L3 = "L3"
_KNOWN_LEVELS = frozenset({LEVEL_L1, LEVEL_L2, LEVEL_L3})
_UNATTENDED_LEVELS = frozenset({LEVEL_L2, LEVEL_L3})

MODE_SPECIFIED = "SPECIFIED"
MODE_BOUNDED = "BOUNDED"
_LEVEL_FOR_MODE = {
    MODE_SPECIFIED: LEVEL_L2,
    MODE_BOUNDED: LEVEL_L3,
}

STATUS_ACTIVE = "Active"
_INACTIVE_GRANT_STATUSES = frozenset({"Suspended", "Revoked", "Expired"})

# Keys that would put a raw account, PAN, or login secret on the agent.
_FORBIDDEN_KEYS = frozenset(
    {
        "account_no",
        "account_number",
        "bank_account",
        "bank_card_no",
        "card_no",
        "card_number",
        "pan",
        "primary_account_number",
        "alipay_logon_id",
        "alipay_user_id",
        "logon_id",
        "login_id",
        "buyer_logon_id",
        "password",
        "pay_password",
        "payment_password",
        "login_secret",
        "login_password",
    }
)
_PAN_RE = re.compile(r"^\d{13,19}$")
_ALIPAY_TIME = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})$"
)


class Act2Rejected(ValueError):
    """The payment token or delegated authorization cannot be used."""


@dataclass(frozen=True, slots=True)
class Act2Authorization:
    """Agent-facing grant. Token id and limits only. Never a raw account."""

    authorization_level: str
    delegation_id: str | None
    payment_proof: str | None
    agreement_no: str | None
    delegation_mode: str | None
    max_total_amount: str | None
    max_single_amount: str | None
    times_limit: int | None
    validity_start_time: datetime | None
    validity_end_time: datetime | None
    currency: str
    status: str | None
    agent_id: str | None
    instrument_bound: bool


def parse_payment_token(payload: Mapping[str, Any] | None) -> Act2Authorization:
    """Parse a payment token / IAC view. Raw account material is rejected."""
    if payload is None:
        raise Act2Rejected("missing_authorization")
    if not isinstance(payload, Mapping):
        raise Act2Rejected("malformed_authorization")
    _reject_raw_account_material(payload)

    mode = _optional_text(payload.get("delegation_mode"))
    if mode is not None:
        mode = mode.upper()
        if mode not in _LEVEL_FOR_MODE:
            raise Act2Rejected("unknown_delegation_mode")

    level = _resolve_level(payload.get("authorization_level"), mode)
    currency = (_optional_text(payload.get("currency")) or "CNY").upper()
    status = _optional_text(payload.get("status"))
    delegation_id = _optional_text(payload.get("delegation_id"))
    payment_proof = _optional_text(payload.get("payment_proof"))
    agreement_no = _optional_text(payload.get("agreement_no"))
    agent_id = _optional_text(payload.get("agent_id"))

    max_total = _optional_amount(payload.get("max_total_amount"))
    max_single = _optional_amount(_commerce_value(payload, "max_single_amount"))
    if max_single is None:
        max_single = _optional_amount(payload.get("max_single_amount"))
    times_limit = _optional_count(payload.get("times_limit"))
    start = _optional_time(payload.get("validity_start_time"))
    end = _optional_time(payload.get("validity_end_time"))

    bound = bool(agreement_no or payment_proof)
    return Act2Authorization(
        authorization_level=level,
        delegation_id=delegation_id,
        payment_proof=payment_proof,
        agreement_no=agreement_no,
        delegation_mode=mode,
        max_total_amount=max_total,
        max_single_amount=max_single,
        times_limit=times_limit,
        validity_start_time=start,
        validity_end_time=end,
        currency=currency,
        status=status,
        agent_id=agent_id,
        instrument_bound=bound,
    )


def unattended_charge_allowed(
    grant: Act2Authorization,
    *,
    amount: str,
    currency: str,
    now: datetime,
    spent_amount: str = "0",
    used_count: int = 0,
) -> str | None:
    """Return a reject/pending reason, or None when unattended charge may proceed.

    L2/L3 with a still-valid grant and a charge inside amount/count
    limits may proceed. L1, missing grant, expired grant, over-limit
    charge, first bind, and instant-pay confirmation do not succeed
    unattended.
    """
    if grant.authorization_level not in _KNOWN_LEVELS:
        return "unknown_authorization_level"
    if grant.authorization_level == LEVEL_L1:
        return "user_confirmation_required"
    if grant.authorization_level not in _UNATTENDED_LEVELS:
        return "unknown_authorization_level"
    if not grant.delegation_id:
        return "missing_delegation_id"
    expected_mode = (
        MODE_SPECIFIED if grant.authorization_level == LEVEL_L2 else MODE_BOUNDED
    )
    if grant.delegation_mode and grant.delegation_mode != expected_mode:
        return "delegation_mode_mismatch"
    if grant.status and grant.status != STATUS_ACTIVE:
        if grant.status in _INACTIVE_GRANT_STATUSES:
            return "grant_not_active"
        return "grant_not_active"
    if grant.validity_end_time is None:
        return "missing_validity_end_time"
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    if grant.validity_start_time is not None and moment < grant.validity_start_time:
        return "grant_not_yet_valid"
    if moment >= grant.validity_end_time:
        return "grant_expired"
    if grant.max_total_amount is None:
        return "missing_max_total_amount"
    if grant.times_limit is None:
        # Count cap is an Alipay AI付 published field (``times_limit``).
        # The IIFAA IAC table does not name it. Unattended charge still
        # requires a count window, so a missing cap fails closed.
        return "missing_times_limit"
    if not grant.instrument_bound:
        return "first_bind_required"
    try:
        charge = Decimal(normalize_amount(amount))
        cap = Decimal(normalize_amount(grant.max_total_amount))
        spent = Decimal(normalize_amount(spent_amount))
    except (InvalidOperation, ValueError):
        return "amount_unreadable"
    if charge <= 0:
        return "amount_unreadable"
    if grant.currency.strip().upper() != currency.strip().upper():
        return "currency_mismatch"
    if grant.max_single_amount is not None:
        single = Decimal(normalize_amount(grant.max_single_amount))
        if charge > single:
            return "amount_over_limit"
    if spent + charge > cap:
        return "amount_over_limit"
    if used_count >= grant.times_limit:
        return "count_over_limit"
    return None


def _resolve_level(raw_level: object, mode: str | None) -> str:
    text = _optional_text(raw_level)
    if text is not None:
        level = text.upper()
        if level not in _KNOWN_LEVELS:
            raise Act2Rejected("unknown_authorization_level")
        if mode is not None and level != LEVEL_L1:
            expected = _LEVEL_FOR_MODE[mode]
            if level != expected:
                raise Act2Rejected("authorization_level_mismatch")
        return level
    if mode is not None:
        return _LEVEL_FOR_MODE[mode]
    return LEVEL_L1


def _reject_raw_account_material(payload: Mapping[str, Any]) -> None:
    for key, value in payload.items():
        lowered = str(key).strip().lower()
        if lowered in _FORBIDDEN_KEYS:
            raise Act2Rejected("raw_account_material")
        if isinstance(value, Mapping):
            _reject_raw_account_material(value)
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    _reject_raw_account_material(item)
            continue
        if lowered in {
            "payment_proof",
            "delegation_id",
            "agreement_no",
            "trade_no",
            "out_trade_no",
            "agent_id",
            "intent_id",
            "resource_id",
            "external_delegation_id",
        }:
            continue
        text = str(value).strip() if value is not None else ""
        if _PAN_RE.fullmatch(text.replace(" ", "").replace("-", "")):
            raise Act2Rejected("raw_account_material")


def _commerce_value(payload: Mapping[str, Any], name: str) -> object:
    ext = payload.get("ext")
    if not isinstance(ext, Mapping):
        return None
    commerce = ext.get("commerce")
    if not isinstance(commerce, Mapping):
        return None
    return commerce.get(name)


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_amount(value: object) -> str | None:
    if value is None or value == "":
        return None
    try:
        return normalize_amount(str(value))
    except ValueError as exc:
        raise Act2Rejected("amount_unreadable") from exc


def _optional_count(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise Act2Rejected("times_limit_unreadable") from exc
    if count < 0:
        raise Act2Rejected("times_limit_unreadable")
    return count


def _optional_time(value: object) -> datetime | None:
    text = _optional_text(value)
    if text is None:
        return None
    candidate = text
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    match = _ALIPAY_TIME.fullmatch(candidate)
    if match:
        candidate = f"{match.group(1)}T{match.group(2)}+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise Act2Rejected("validity_unreadable") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
