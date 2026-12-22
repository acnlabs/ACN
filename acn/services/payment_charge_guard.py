"""Occupy a payment task before a channel charge.

A succeeded debit on the same payment task blocks a second charge,
even when the caller brings a new idempotency key or checkout session.
A failed attempt may be retried. Occupancy is keyed by payment task.
"""

from __future__ import annotations

from acn.core.entities.ledger_entry import LedgerDirection, LedgerEntry, LedgerEntryStatus
from acn.protocols.ap2.core import PaymentTask, PaymentTaskStatus
from acn.services.ledger_service import LedgerService

_OCCUPY_TTL_SECONDS = 15 * 60
_PAID_STATUSES = frozenset(
    {
        PaymentTaskStatus.PAYMENT_CONFIRMED,
        PaymentTaskStatus.PAYMENT_RELEASED,
        PaymentTaskStatus.TASK_COMPLETED,
    }
)


class PaymentAlreadyCharged(ValueError):
    """This payment task already has a successful debit."""


class PaymentChargeOccupied(ValueError):
    """Another charge attempt already holds this payment task."""


class PaymentNotChargeable(ValueError):
    """This payment task cannot start or resume a charge."""


class PaymentIdentityConflict(ValueError):
    """The same attempt key was reused with a different order identity."""


_CHARGEABLE_STATUSES = frozenset(
    {
        PaymentTaskStatus.CREATED,
        PaymentTaskStatus.PAYMENT_REQUESTED,
        PaymentTaskStatus.PAYMENT_PENDING,
        PaymentTaskStatus.PAYMENT_FAILED,
    }
)


def _occupy_key(payment_task_id: str) -> str:
    return f"acn:payment:charge:{payment_task_id}"


def _identity_key(payment_task_id: str, attempt_key: str) -> str:
    return f"acn:payment:charge-id:{payment_task_id}:{attempt_key}"


async def succeeded_debit_for_task(
    ledger: LedgerService,
    payment_task_id: str,
) -> LedgerEntry | None:
    rows = await ledger.list_by_payment_task_id(payment_task_id)
    for row in rows:
        if (
            row.direction is LedgerDirection.DEBIT
            and row.status is LedgerEntryStatus.SUCCEEDED
        ):
            return row
    return None


async def refuse_if_already_paid(
    ledger: LedgerService,
    task: PaymentTask,
    *,
    idempotency_key: str,
) -> None:
    """Refuse a new charge when this task cannot start one.

    Only created, requested, pending, and failed payments may start.
    A same-key replay of an already succeeded debit is left for the
    caller to resolve from the ledger. Cancelled and refunded payments
    cannot be restarted.
    """
    if task.status is PaymentTaskStatus.CANCELLED:
        raise PaymentNotChargeable("payment_cancelled")
    if task.status is PaymentTaskStatus.REFUNDED:
        raise PaymentNotChargeable("payment_refunded")
    if task.status not in _CHARGEABLE_STATUSES and task.status not in _PAID_STATUSES:
        raise PaymentNotChargeable("payment_not_chargeable")
    paid = await succeeded_debit_for_task(ledger, task.task_id)
    if paid is not None and paid.idempotency_key != idempotency_key:
        raise PaymentAlreadyCharged("payment_already_succeeded")
    if task.status in _PAID_STATUSES and (
        paid is None or paid.idempotency_key != idempotency_key
    ):
        raise PaymentAlreadyCharged("payment_already_succeeded")


async def occupy_payment_charge(
    redis: object,
    payment_task_id: str,
    attempt_key: str,
) -> bool:
    """Hold the payment task for this attempt.

    Return True when this call created the hold. The same attempt key
    does not start a second hold; the caller must read the first result
    instead of charging again. A different key is refused.
    """
    key = _occupy_key(payment_task_id)
    created = await redis.set(  # type: ignore[attr-defined]
        key,
        attempt_key,
        nx=True,
        ex=_OCCUPY_TTL_SECONDS,
    )
    if created:
        return True
    current = await redis.get(key)  # type: ignore[attr-defined]
    if isinstance(current, bytes):
        current = current.decode()
    if current == attempt_key:
        return False
    raise PaymentChargeOccupied("payment_charge_in_progress")


async def bind_charge_identity(
    redis: object,
    payment_task_id: str,
    attempt_key: str,
    identity: str,
) -> None:
    """Bind the first checkout or challenge identity to this attempt key."""
    token = identity.strip()
    if not token:
        raise PaymentIdentityConflict("payment_identity_conflict")
    key = _identity_key(payment_task_id, attempt_key)
    created = await redis.set(  # type: ignore[attr-defined]
        key,
        token,
        nx=True,
        ex=_OCCUPY_TTL_SECONDS,
    )
    if created:
        return
    current = await redis.get(key)  # type: ignore[attr-defined]
    if isinstance(current, bytes):
        current = current.decode()
    if current == token:
        return
    raise PaymentIdentityConflict("payment_identity_conflict")


async def release_payment_charge(
    redis: object,
    payment_task_id: str,
    attempt_key: str,
) -> None:
    """Drop occupancy when this attempt did not succeed."""
    key = _occupy_key(payment_task_id)
    current = await redis.get(key)  # type: ignore[attr-defined]
    if isinstance(current, bytes):
        current = current.decode()
    if current == attempt_key:
        await redis.delete(key)  # type: ignore[attr-defined]
