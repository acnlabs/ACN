"""Seat payment idempotency keys.

New outbound keys use one scheme:

    seat:{task_id}:{participation_id}:{payment_action}

``payment_action`` is ``pay``, ``refund``, ``release``, or
``release_partial``. Amount, payer, and payee are not part of the
key. Two seats of the same recipient differ by ``participation_id``.
A retry of the same seat and action reuses the same key. The older
outbound key ``{task_id}:{participation_id}:pay`` remains recognizable
so a retry cannot pay twice.
"""

from __future__ import annotations

SEAT_DEDUP_PREFIX = "seat"
PAYMENT_ACTIONS = frozenset({"pay", "refund", "release", "release_partial"})


def seat_dedup_key(
    task_id: str,
    participation_id: str,
    payment_action: str,
) -> str:
    """Build the outbound Idempotency-Key for one seat payment action."""
    action = payment_action.strip()
    if action not in PAYMENT_ACTIONS:
        raise ValueError(f"unsupported payment_action: {payment_action}")
    task = task_id.strip()
    participation = participation_id.strip() or "task"
    if not task:
        raise ValueError("seat dedup key needs task_id")
    return f"{SEAT_DEDUP_PREFIX}:{task}:{participation}:{action}"


def legacy_seat_pay_key(task_id: str, participation_id: str) -> str:
    """Old outbound key used before payment_action was distinguished."""
    participation = participation_id.strip() or "task"
    return f"{task_id.strip()}:{participation}:pay"


def legacy_seat_keys(
    task_id: str,
    participation_id: str,
    payment_action: str,
) -> tuple[str, ...]:
    """New key plus older keys ACN may already have stored."""
    current = seat_dedup_key(task_id, participation_id, payment_action)
    keys = [current]
    participation = participation_id.strip()
    if participation:
        keys.append(legacy_seat_pay_key(task_id, participation))
    # Preserve order, drop duplicates.
    seen: set[str] = set()
    ordered: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            ordered.append(key)
    return tuple(ordered)


def already_paid_with_known_key(
    stored_keys: object,
    task_id: str,
    participation_id: str,
    payment_action: str,
) -> bool:
    """True when any recognized key for this seat action is already stored."""
    if not isinstance(stored_keys, (list, tuple, set)):
        return False
    known = set(legacy_seat_keys(task_id, participation_id, payment_action))
    return any(str(item) in known for item in stored_keys)
