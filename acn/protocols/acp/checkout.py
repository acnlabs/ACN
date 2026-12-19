"""Parse an ACP checkout session and checkout payment token.

A parsed checkout token is not a successful payment. The human still
has to click Buy and confirm the order, address, and payment. 3DS may
require another authentication step.

Published field names used here, not invented as OpenAI's or Stripe's
spec:

ACP checkout (https://www.agenticcommerce.dev/docs/reference/checkout
and https://www.agenticcommerce.dev/docs/concepts/lifecycle):
- ``id``, ``status``, ``currency``, ``totals``, ``line_items``
- ``fulfillment_address`` / ``fulfillment_details``
- ``payment_data.token``, ``payment_data.provider``
- session statuses ``not_ready_for_payment``, ``ready_for_payment``,
  ``in_progress``, ``completed``, ``canceled``

ACP OpenAPI 2026-01-30
(https://github.com/agentic-commerce-protocol/agentic-commerce-protocol):
- ``payment_data.handler_id``, ``instrument.credential.type``,
  ``instrument.credential.token``
- statuses ``incomplete``, ``requires_escalation``,
  ``authentication_required``, ``pending_approval``,
  ``complete_in_progress``, ``expired``
- credential type ``spt``

Stripe Shared Payment Token docs name the token ``spt`` /
``shared_payment_granted_token``. This parser reads the ACP
``payment_data`` token. It does not treat a parsed token as a charge.

``human_confirmed`` is not an ACP field. It is an ACN integration
argument meaning the human clicked Buy and confirmed the order.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from acn.core.entities.ledger_entry import normalize_amount

STATUS_INCOMPLETE = "incomplete"
STATUS_NOT_READY = "not_ready_for_payment"
STATUS_REQUIRES_ESCALATION = "requires_escalation"
STATUS_AUTHENTICATION_REQUIRED = "authentication_required"
STATUS_READY = "ready_for_payment"
STATUS_PENDING_APPROVAL = "pending_approval"
STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETE_IN_PROGRESS = "complete_in_progress"
STATUS_COMPLETED = "completed"
STATUS_CANCELED = "canceled"
STATUS_EXPIRED = "expired"

_KNOWN_STATUSES = frozenset(
    {
        STATUS_INCOMPLETE,
        STATUS_NOT_READY,
        STATUS_REQUIRES_ESCALATION,
        STATUS_AUTHENTICATION_REQUIRED,
        STATUS_READY,
        STATUS_PENDING_APPROVAL,
        STATUS_IN_PROGRESS,
        STATUS_COMPLETE_IN_PROGRESS,
        STATUS_COMPLETED,
        STATUS_CANCELED,
        STATUS_EXPIRED,
    }
)
_FAILED_STATUSES = frozenset({STATUS_CANCELED, STATUS_EXPIRED})
_PENDING_STATUSES = frozenset(
    {
        STATUS_INCOMPLETE,
        STATUS_NOT_READY,
        STATUS_REQUIRES_ESCALATION,
        STATUS_AUTHENTICATION_REQUIRED,
        STATUS_READY,
        STATUS_PENDING_APPROVAL,
        STATUS_IN_PROGRESS,
        STATUS_COMPLETE_IN_PROGRESS,
        STATUS_COMPLETED,
    }
)

# ISO 4217 minor-unit exponents for currencies this parser will convert.
# ACP totals ``amount`` is published as minor units. Unknown currencies
# fail closed rather than guessing an exponent.
_MINOR_UNITS = {
    "usd": 2,
    "eur": 2,
    "gbp": 2,
    "cny": 2,
    "cad": 2,
    "aud": 2,
    "hkd": 2,
    "sgd": 2,
    "jpy": 0,
    "krw": 0,
}

_FORBIDDEN_KEYS = frozenset(
    {
        "card_number",
        "card_no",
        "pan",
        "primary_account_number",
        "cvv",
        "cvc",
        "password",
        "pay_password",
    }
)
_PAN_RE = re.compile(r"^\d{13,19}$")


class AcpRejected(ValueError):
    """The checkout session or checkout token cannot be used."""


@dataclass(frozen=True, slots=True)
class AcpCheckout:
    """Parsed ACP checkout. Token and session id only. Never a PAN."""

    checkout_session_id: str
    status: str
    currency: str
    amount: str
    payment_token: str
    provider: str | None
    credential_type: str | None
    fulfillment_confirmed: bool
    order_id: str | None


def parse_checkout_token(payload: Mapping[str, Any] | None) -> AcpCheckout:
    """Parse a checkout session / checkout token. Missing token is rejected."""
    if payload is None:
        raise AcpRejected("missing_checkout")
    if not isinstance(payload, Mapping):
        raise AcpRejected("malformed_checkout")
    _reject_raw_card_material(payload)

    session_id = _session_id(payload)
    if not session_id:
        raise AcpRejected("missing_checkout_session_id")

    status = (_optional_text(payload.get("status")) or "").strip().lower()
    if not status:
        raise AcpRejected("missing_status")
    if status not in _KNOWN_STATUSES:
        raise AcpRejected("unknown_status")

    currency = (_optional_text(payload.get("currency")) or "").strip().lower()
    if not currency:
        raise AcpRejected("missing_currency")

    amount = _amount_from_totals(payload.get("totals"), currency)
    token, provider, credential_type = _payment_token(payload)
    if not token:
        raise AcpRejected("missing_token")
    if provider is not None and provider not in {"stripe"}:
        raise AcpRejected("unsupported_provider")

    order = payload.get("order")
    order_id = None
    if isinstance(order, Mapping):
        order_id = _optional_text(order.get("id"))

    return AcpCheckout(
        checkout_session_id=session_id,
        status=status,
        currency=currency,
        amount=amount,
        payment_token=token,
        provider=provider,
        credential_type=credential_type,
        fulfillment_confirmed=_has_fulfillment(payload),
        order_id=order_id,
    )


def human_checkout_pending_reason(
    checkout: AcpCheckout,
    *,
    human_confirmed: bool,
) -> str | None:
    """Return a pending/failed reason, or None when Stripe acceptance may start.

    A parsed token is not success. Until the human clicks Buy and
    confirms the order, address, and payment, the result stays pending.
    """
    if checkout.status in _FAILED_STATUSES:
        return checkout.status
    if checkout.status not in _PENDING_STATUSES:
        return "unknown_status"
    if checkout.status == STATUS_AUTHENTICATION_REQUIRED:
        return "requires_action"
    if not human_confirmed:
        return "human_confirmation_required"
    if not checkout.fulfillment_confirmed:
        return "address_confirmation_required"
    if checkout.status in {
        STATUS_INCOMPLETE,
        STATUS_NOT_READY,
        STATUS_REQUIRES_ESCALATION,
        STATUS_PENDING_APPROVAL,
    }:
        return "human_confirmation_required"
    if checkout.status in {
        STATUS_IN_PROGRESS,
        STATUS_COMPLETE_IN_PROGRESS,
        STATUS_COMPLETED,
    }:
        return "retrieve_only"
    return None


def _session_id(payload: Mapping[str, Any]) -> str | None:
    return _optional_text(payload.get("id")) or _optional_text(
        payload.get("checkout_session_id")
    )


def _payment_token(
    payload: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None]:
    payment_data = payload.get("payment_data")
    if not isinstance(payment_data, Mapping):
        token = _optional_text(payload.get("token"))
        provider = _optional_text(payload.get("provider"))
        return token, provider.lower() if provider else None, None

    provider = _optional_text(payment_data.get("provider"))
    token = _optional_text(payment_data.get("token"))
    credential_type = None
    instrument = payment_data.get("instrument")
    if isinstance(instrument, Mapping):
        credential = instrument.get("credential")
        if isinstance(credential, Mapping):
            credential_type = _optional_text(credential.get("type"))
            token = token or _optional_text(credential.get("token"))
    return token, provider.lower() if provider else None, credential_type


def _has_fulfillment(payload: Mapping[str, Any]) -> bool:
    address = payload.get("fulfillment_address")
    if isinstance(address, Mapping) and _optional_text(address.get("line_one")):
        return True
    details = payload.get("fulfillment_details")
    if isinstance(details, Mapping) and (
        _optional_text(details.get("line_one"))
        or _optional_text(details.get("name"))
    ):
        return True
    selected = payload.get("selected_fulfillment_options")
    if isinstance(selected, list) and selected:
        return True
    return False


def _amount_from_totals(totals: object, currency: str) -> str:
    if not isinstance(totals, list) or not totals:
        raise AcpRejected("missing_totals")
    raw_amount = None
    for item in totals:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("type") or "").strip().lower() == "total":
            raw_amount = item.get("amount")
            break
    if raw_amount is None:
        raise AcpRejected("missing_total_amount")
    exponent = _MINOR_UNITS.get(currency)
    if exponent is None:
        raise AcpRejected("unknown_currency")
    try:
        minor = Decimal(str(raw_amount).strip())
    except (InvalidOperation, ValueError) as exc:
        raise AcpRejected("amount_unreadable") from exc
    if not minor.is_finite() or minor <= 0:
        raise AcpRejected("amount_unreadable")
    scaled = (minor / (Decimal(10) ** exponent)).quantize(
        Decimal(10) ** -exponent
    )
    try:
        return normalize_amount(format(scaled, "f"))
    except ValueError as exc:
        raise AcpRejected("amount_unreadable") from exc


def _reject_raw_card_material(payload: Mapping[str, Any]) -> None:
    for key, value in payload.items():
        lowered = str(key).strip().lower()
        if lowered in _FORBIDDEN_KEYS:
            raise AcpRejected("raw_card_material")
        if isinstance(value, Mapping):
            _reject_raw_card_material(value)
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    _reject_raw_card_material(item)
            continue
        if lowered in {
            "token",
            "id",
            "checkout_session_id",
            "handler_id",
            "provider",
        }:
            continue
        text = str(value).strip() if value is not None else ""
        if _PAN_RE.fullmatch(text.replace(" ", "").replace("-", "")):
            raise AcpRejected("raw_card_material")


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
