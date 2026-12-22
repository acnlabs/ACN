"""Reserve refund capacity before the channel confirms a credit.

Succeeded credits alone cannot stop two in-flight refunds from both
passing the remaining-amount check. Reservation is keyed by payment
task and held by refund idempotency key. INCRBY is the atomic step so
the same path works on Redis and on the in-memory test double.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from acn.core.entities.ledger_entry import normalize_amount

_RESERVE_TTL_SECONDS = 15 * 60


class RefundCapacityExceeded(ValueError):
    """This refund would push reserved credits over the paid amount."""


def _cents(amount: str) -> int:
    try:
        value = Decimal(normalize_amount(amount))
    except (InvalidOperation, ValueError) as exc:
        raise RefundCapacityExceeded("amount_unreadable") from exc
    return int((value * 100).quantize(Decimal("1")))


def _reserved_key(payment_task_id: str) -> str:
    return f"acn:payment:refund:{payment_task_id}"


def _hold_key(payment_task_id: str, refund_key: str) -> str:
    return f"acn:payment:refund:{payment_task_id}:{refund_key}"


async def reserve_refund_capacity(
    redis: object,
    payment_task_id: str,
    refund_key: str,
    *,
    amount: str,
    original_amount: str,
) -> None:
    """Hold refund capacity for this key, or refuse an over-refund."""
    added = _cents(amount)
    cap = _cents(original_amount)
    if added <= 0:
        raise RefundCapacityExceeded("refund_exceeds_original")
    hold_key = _hold_key(payment_task_id, refund_key)
    created = await redis.set(  # type: ignore[attr-defined]
        hold_key,
        added,
        nx=True,
        ex=_RESERVE_TTL_SECONDS,
    )
    if not created:
        return
    reserved_key = _reserved_key(payment_task_id)
    new_total = int(
        await redis.incrby(reserved_key, added)  # type: ignore[attr-defined]
    )
    await redis.expire(reserved_key, _RESERVE_TTL_SECONDS)  # type: ignore[attr-defined]
    if new_total > cap:
        await redis.decrby(reserved_key, added)  # type: ignore[attr-defined]
        await redis.delete(hold_key)  # type: ignore[attr-defined]
        raise RefundCapacityExceeded("refund_exceeds_original")


async def release_refund_capacity(
    redis: object,
    payment_task_id: str,
    refund_key: str,
) -> None:
    """Drop a reservation when this refund did not succeed."""
    hold_key = _hold_key(payment_task_id, refund_key)
    held = await redis.get(hold_key)  # type: ignore[attr-defined]
    if held is None:
        return
    if isinstance(held, bytes):
        held = held.decode()
    try:
        added = int(held)
    except (TypeError, ValueError):
        added = 0
    reserved_key = _reserved_key(payment_task_id)
    if added:
        current = int(
            await redis.decrby(reserved_key, added)  # type: ignore[attr-defined]
        )
        if current < 0:
            await redis.set(reserved_key, 0)  # type: ignore[attr-defined]
    await redis.delete(hold_key)  # type: ignore[attr-defined]
