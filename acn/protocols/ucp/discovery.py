"""Parse UCP retail discovery, checkout intent, and after-sales.

A discovered offer is not a successful payment. Production checkout
keeps the customer inside Google Pay. The human completes payment in
Google Pay / the wallet.

Published field names used here, not invented as Google's spec:

UCP catalog (https://ucp.dev/specification/shopping/catalog/):
- capabilities ``dev.ucp.shopping.catalog.search`` /
  ``dev.ucp.shopping.catalog.lookup``
- ``query``, ``products``, product ``id``, variant ``id``
- catalog responses are not transactional commitments

UCP checkout (https://ucp.dev/latest/specification/shopping/checkout/):
- ``id``, ``status``, ``currency``, ``totals``, ``line_items``
- ``continue_url``, ``payment.instruments``
- instrument ``handler_id``, ``credential.token``
- statuses ``incomplete``, ``requires_escalation``,
  ``ready_for_complete``, ``complete_in_progress``, ``completed``,
  ``canceled``

Google UCP native checkout
(https://developers.google.com/merchant/ucp/guides/checkout/native):
- payment handler ``com.google.pay``
- token at ``payment.instruments[0].credential.token``
- the human stays in the Google Pay UI

UCP order / after-sales
(https://ucp.dev/latest/specification/shopping/order/):
- order ``id``, ``checkout_id``, ``adjustments``
- adjustment ``id``, ``type``, ``occurred_at``, ``status``
- adjustment types include ``refund`` and ``return``
- adjustment status enum ``pending``, ``completed``, ``failed``

``human_completed`` is not a UCP field. It is an ACN integration
argument meaning the human finished Google Pay.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from acn.core.entities.ledger_entry import normalize_amount

CHECKOUT_INCOMPLETE = "incomplete"
CHECKOUT_REQUIRES_ESCALATION = "requires_escalation"
CHECKOUT_READY = "ready_for_complete"
CHECKOUT_IN_PROGRESS = "complete_in_progress"
CHECKOUT_COMPLETED = "completed"
CHECKOUT_CANCELED = "canceled"

_KNOWN_CHECKOUT_STATUSES = frozenset(
    {
        CHECKOUT_INCOMPLETE,
        CHECKOUT_REQUIRES_ESCALATION,
        CHECKOUT_READY,
        CHECKOUT_IN_PROGRESS,
        CHECKOUT_COMPLETED,
        CHECKOUT_CANCELED,
    }
)

ADJUSTMENT_PENDING = "pending"
ADJUSTMENT_COMPLETED = "completed"
ADJUSTMENT_FAILED = "failed"
_KNOWN_ADJUSTMENT_STATUSES = frozenset(
    {ADJUSTMENT_PENDING, ADJUSTMENT_COMPLETED, ADJUSTMENT_FAILED}
)
_AFTER_SALES_TYPES = frozenset({"refund", "return"})

GOOGLE_PAY_HANDLER = "com.google.pay"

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
    }
)
_PAN_RE = re.compile(r"^\d{13,19}$")


class UcpRejected(ValueError):
    """The discovery, checkout, or after-sales payload cannot be used."""


@dataclass(frozen=True, slots=True)
class UcpDiscovery:
    """Parsed catalog discovery. An offer is not a payment."""

    query: str | None
    product_ids: tuple[str, ...]
    variant_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UcpCheckout:
    """Parsed UCP checkout intent. Starting checkout is not payment."""

    checkout_id: str
    status: str
    currency: str
    amount: str
    handler_id: str | None
    payment_token: str | None
    continue_url: str | None
    order_id: str | None


@dataclass(frozen=True, slots=True)
class UcpAfterSales:
    """Parsed refund or return adjustment. Not original-payment success."""

    order_id: str
    checkout_id: str
    adjustment_id: str
    adjustment_type: str
    status: str
    amount: str | None
    currency: str


def parse_discovery(payload: Mapping[str, Any] | None) -> UcpDiscovery:
    """Parse catalog search or lookup. Discovery is not payment success."""
    if payload is None:
        raise UcpRejected("missing_discovery")
    if not isinstance(payload, Mapping):
        raise UcpRejected("malformed_discovery")
    products = payload.get("products")
    if not isinstance(products, list) or not products:
        raise UcpRejected("missing_products")
    product_ids: list[str] = []
    variant_ids: list[str] = []
    for product in products:
        if not isinstance(product, Mapping):
            raise UcpRejected("malformed_product")
        product_id = _optional_text(product.get("id"))
        if not product_id:
            raise UcpRejected("missing_product_id")
        product_ids.append(product_id)
        variants = product.get("variants")
        if isinstance(variants, list):
            for variant in variants:
                if isinstance(variant, Mapping):
                    variant_id = _optional_text(variant.get("id"))
                    if variant_id:
                        variant_ids.append(variant_id)
    return UcpDiscovery(
        query=_optional_text(payload.get("query")),
        product_ids=tuple(product_ids),
        variant_ids=tuple(variant_ids),
    )


def parse_checkout(payload: Mapping[str, Any] | None) -> UcpCheckout:
    """Parse a checkout session / checkout intent. Not payment success."""
    if payload is None:
        raise UcpRejected("missing_checkout")
    if not isinstance(payload, Mapping):
        raise UcpRejected("malformed_checkout")
    _reject_raw_card_material(payload)

    checkout_id = _optional_text(payload.get("id"))
    if not checkout_id:
        raise UcpRejected("missing_checkout_id")
    status = (_optional_text(payload.get("status")) or "").strip().lower()
    if not status:
        raise UcpRejected("missing_status")
    if status not in _KNOWN_CHECKOUT_STATUSES:
        raise UcpRejected("unknown_status")
    currency = (_optional_text(payload.get("currency")) or "").strip().lower()
    if not currency:
        raise UcpRejected("missing_currency")
    amount = _amount_from_totals(payload.get("totals"), currency)
    handler_id, token = _google_pay_instrument(payload)
    order = payload.get("order")
    order_id = None
    if isinstance(order, Mapping):
        order_id = _optional_text(order.get("id"))
    return UcpCheckout(
        checkout_id=checkout_id,
        status=status,
        currency=currency,
        amount=amount,
        handler_id=handler_id,
        payment_token=token,
        continue_url=_optional_text(payload.get("continue_url")),
        order_id=order_id,
    )


def parse_after_sales(payload: Mapping[str, Any] | None) -> UcpAfterSales:
    """Parse a refund or return adjustment. Not original-payment success."""
    if payload is None:
        raise UcpRejected("missing_after_sales")
    if not isinstance(payload, Mapping):
        raise UcpRejected("malformed_after_sales")
    order_id = _optional_text(payload.get("id"))
    checkout_id = _optional_text(payload.get("checkout_id"))
    if not order_id:
        raise UcpRejected("missing_order_id")
    if not checkout_id:
        raise UcpRejected("missing_checkout_id")
    currency = (_optional_text(payload.get("currency")) or "").strip().lower()
    if not currency:
        raise UcpRejected("missing_currency")
    adjustments = payload.get("adjustments")
    if not isinstance(adjustments, list) or not adjustments:
        raise UcpRejected("missing_adjustments")
    chosen: Mapping[str, Any] | None = None
    for item in adjustments:
        if not isinstance(item, Mapping):
            continue
        kind = (_optional_text(item.get("type")) or "").strip().lower()
        if kind in _AFTER_SALES_TYPES:
            chosen = item
            break
    if chosen is None:
        raise UcpRejected("missing_refund_or_return")
    adjustment_id = _optional_text(chosen.get("id"))
    if not adjustment_id:
        raise UcpRejected("missing_adjustment_id")
    status = (_optional_text(chosen.get("status")) or "").strip().lower()
    if status not in _KNOWN_ADJUSTMENT_STATUSES:
        raise UcpRejected("unknown_adjustment_status")
    amount = _optional_adjustment_amount(chosen.get("totals"), currency)
    return UcpAfterSales(
        order_id=order_id,
        checkout_id=checkout_id,
        adjustment_id=adjustment_id,
        adjustment_type=(_optional_text(chosen.get("type")) or "").strip().lower(),
        status=status,
        amount=amount,
        currency=currency,
    )


def checkout_pending_reason(
    checkout: UcpCheckout,
    *,
    human_completed: bool,
) -> str | None:
    """Return a pending/failed reason, or None when Google Pay may be checked."""
    if checkout.status == CHECKOUT_CANCELED:
        return CHECKOUT_CANCELED
    if checkout.status not in _KNOWN_CHECKOUT_STATUSES:
        return "unknown_status"
    if not human_completed:
        return "human_in_google_pay"
    if checkout.status in {
        CHECKOUT_INCOMPLETE,
        CHECKOUT_REQUIRES_ESCALATION,
        CHECKOUT_READY,
        CHECKOUT_IN_PROGRESS,
    }:
        return "human_in_google_pay"
    return None


def _google_pay_instrument(
    payload: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    payment = payload.get("payment")
    if not isinstance(payment, Mapping):
        return None, None
    instruments = payment.get("instruments")
    if not isinstance(instruments, list):
        return None, None
    for instrument in instruments:
        if not isinstance(instrument, Mapping):
            continue
        handler_id = _optional_text(instrument.get("handler_id"))
        credential = instrument.get("credential")
        token = None
        if isinstance(credential, Mapping):
            token = _optional_text(credential.get("token"))
        if handler_id or token:
            return handler_id, token
    return None, None


def _amount_from_totals(totals: object, currency: str) -> str:
    if not isinstance(totals, list) or not totals:
        raise UcpRejected("missing_totals")
    raw_amount = None
    for item in totals:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("type") or "").strip().lower() == "total":
            raw_amount = item.get("amount")
            break
    if raw_amount is None:
        raise UcpRejected("missing_total_amount")
    return _major_amount(raw_amount, currency)


def _optional_adjustment_amount(totals: object, currency: str) -> str | None:
    if totals is None:
        return None
    if not isinstance(totals, list) or not totals:
        return None
    raw_amount = None
    for item in totals:
        if isinstance(item, Mapping) and item.get("amount") is not None:
            raw_amount = item.get("amount")
            break
    if raw_amount is None:
        return None
    text = str(raw_amount).strip().lstrip("-")
    return _major_amount(text, currency)


def _major_amount(raw_amount: object, currency: str) -> str:
    exponent = _MINOR_UNITS.get(currency)
    if exponent is None:
        raise UcpRejected("unknown_currency")
    try:
        minor = Decimal(str(raw_amount).strip())
    except (InvalidOperation, ValueError) as exc:
        raise UcpRejected("amount_unreadable") from exc
    if not minor.is_finite() or minor <= 0:
        raise UcpRejected("amount_unreadable")
    scaled = (minor / (Decimal(10) ** exponent)).quantize(
        Decimal(10) ** -exponent
    )
    try:
        return normalize_amount(format(scaled, "f"))
    except ValueError as exc:
        raise UcpRejected("amount_unreadable") from exc


def _reject_raw_card_material(payload: Mapping[str, Any]) -> None:
    for key, value in payload.items():
        lowered = str(key).strip().lower()
        if lowered in _FORBIDDEN_KEYS:
            raise UcpRejected("raw_card_material")
        if isinstance(value, Mapping):
            _reject_raw_card_material(value)
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    _reject_raw_card_material(item)
            continue
        if lowered in {"token", "id", "handler_id", "checkout_id"}:
            continue
        text = str(value).strip() if value is not None else ""
        if _PAN_RE.fullmatch(text.replace(" ", "").replace("-", "")):
            raise UcpRejected("raw_card_material")


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
