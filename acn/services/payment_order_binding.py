"""Bind a channel receipt to the server-side payment task.

Expected amount, currency, parties, and channel come from the payment
task stored on the server. The caller payload and a receipt that echoes
its own amount are not the authority for those fields.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from acn.core.entities.ledger_entry import normalize_amount
from acn.protocols.ap2.core import PaymentTask


class OrderBindingRejected(ValueError):
    """The offered order does not match the server-side payment task."""


def amounts_match(left: str, right: str) -> bool:
    try:
        return Decimal(normalize_amount(left)) == Decimal(normalize_amount(right))
    except (InvalidOperation, ValueError):
        return False


def _blank(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def stored_order_identity(task: PaymentTask) -> str | None:
    """Return the server-side order id already bound to this payment task."""
    metadata = task.task_metadata if isinstance(task.task_metadata, dict) else {}
    for key in (
        "checkout_session_id",
        "checkout_id",
        "order_id",
        "challenge_id",
        "delegation_id",
    ):
        found = _blank(metadata.get(key))
        if found:
            return found
    return None


def bind_to_payment_task(
    task: PaymentTask,
    *,
    amount: str,
    currency: str,
    channel: str | None = None,
    buyer: str | None = None,
    seller: str | None = None,
    network: str | None = None,
    recipient: str | None = None,
    order_id: str | None = None,
    enforce_order: bool = True,
) -> None:
    """Reject a mismatch against the stored payment task."""
    if not amounts_match(amount, task.amount):
        raise OrderBindingRejected("amount_mismatch")
    offered = currency.strip().lower()
    stored = (task.currency or "").strip().lower()
    if not offered or offered != stored:
        raise OrderBindingRejected("currency_mismatch")
    if buyer is not None and buyer.strip() and buyer.strip() != task.buyer_agent:
        raise OrderBindingRejected("buyer_mismatch")
    if seller is not None and seller.strip() and seller.strip() != task.seller_agent:
        raise OrderBindingRejected("seller_mismatch")
    stored_network = None
    if task.network is not None:
        stored_network = str(task.network.value).strip().lower()
    offered_network = _blank(network)
    if stored_network:
        if not offered_network or offered_network.lower() != stored_network:
            raise OrderBindingRejected("network_mismatch")
    stored_recipient = _blank(task.recipient_wallet)
    offered_recipient = _blank(recipient)
    if stored_recipient:
        if not offered_recipient or offered_recipient != stored_recipient:
            raise OrderBindingRejected("recipient_mismatch")
    stored_order = stored_order_identity(task)
    offered_order = _blank(order_id)
    if stored_order and enforce_order:
        if not offered_order or offered_order != stored_order:
            raise OrderBindingRejected("order_mismatch")
    elif stored_order and offered_order and offered_order != stored_order:
        raise OrderBindingRejected("order_mismatch")
    if channel is not None and task.payment_method is not None:
        method = str(task.payment_method.value).strip().lower()
        offered_channel = channel.strip().lower()
        aliases = {
            "stripe": {"stripe", "spt"},
            "alipay": {"alipay"},
            "google_pay": {"google_pay", "googlepay"},
            "on_chain": {"on_chain", "tempo", "usdc", "eth"},
        }
        allowed = aliases.get(offered_channel, {offered_channel})
        if method not in allowed and offered_channel not in {method}:
            # payment_method is optional on many tasks; only reject when
            # the stored method names a different rail.
            rail_for_method = {
                "stripe": "stripe",
                "alipay": "alipay",
                "google_pay": "google_pay",
            }
            stored_rail = rail_for_method.get(method)
            if stored_rail is not None and stored_rail != offered_channel:
                raise OrderBindingRejected("channel_mismatch")


def bind_authority_receipt(
    task: PaymentTask,
    *,
    amount: str,
    currency: str,
    channel: str | None = None,
    network: str | None = None,
    recipient: str | None = None,
    order_id: str | None = None,
) -> None:
    """Reject an authority receipt that does not match the stored task."""
    bind_to_payment_task(
        task,
        amount=amount,
        currency=currency,
        channel=channel,
        network=network,
        recipient=recipient,
        order_id=order_id,
        enforce_order=False,
    )


def remaining_refundable_amount(*, original_amount: str, already_refunded: str) -> str:
    """Return original minus succeeded refunds. Never negative."""
    try:
        original = Decimal(normalize_amount(original_amount))
        refunded = Decimal(normalize_amount(already_refunded))
    except ValueError as exc:
        raise OrderBindingRejected("amount_unreadable") from exc
    remaining = original - refunded
    if remaining < 0:
        remaining = Decimal("0")
    return normalize_amount(format(remaining, "f"))


def bind_refund_to_original_payment(
    task: PaymentTask,
    *,
    refund_amount: str,
    currency: str,
    remaining_amount: str,
    channel: str | None = None,
) -> None:
    """Bind a refund to the paid order and cap it at remaining refundable.

    Currency and channel still come from the stored payment task. The
    refund amount may be a partial remainder; it must not exceed what
    is still refundable on the original payment.
    """
    bind_to_payment_task(
        task,
        amount=task.amount,
        currency=currency,
        channel=channel,
        enforce_order=False,
    )
    try:
        offered = Decimal(normalize_amount(refund_amount))
        remaining = Decimal(normalize_amount(remaining_amount))
    except ValueError as exc:
        raise OrderBindingRejected("amount_unreadable") from exc
    if offered <= 0:
        raise OrderBindingRejected("refund_amount_invalid")
    if offered > remaining:
        raise OrderBindingRejected("refund_exceeds_remaining")


_BOUND_IDENTITY_FIELDS = ("checkout_session_id", "checkout_id", "challenge_id")


def merge_task_metadata(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge event metadata without replacing a bound order identity."""
    merged: dict[str, Any] = {**existing, **incoming}
    for field in _BOUND_IDENTITY_FIELDS:
        current = existing.get(field)
        offered = incoming.get(field)
        current_text = str(current).strip() if current else ""
        offered_text = str(offered).strip() if offered else ""
        if current_text and offered_text and current_text != offered_text:
            merged[field] = current
            merged[f"rejected_{field}"] = offered
    return merged
