"""Single-seat exit hold shared by the PostgreSQL repository.

Redis applies the same rules in Lua. A hold belongs to one operation id.
Another operation cannot take that assignment, and only the owner can
release it. Reopen cleanup deletes a leave offer only when it still
belongs to the retiring assignment.
"""

from __future__ import annotations


def claim_seat_exit(
    metadata: dict,
    *,
    applicant_id: str,
    expected_assignment_id: str,
    require_offer: bool,
    operation_id: str | None,
) -> bool:
    """Mark this assignment exiting for one operation. Mutates ``metadata``."""
    if metadata.get("assignment_id") != expected_assignment_id:
        return False
    if require_offer and not _offer_matches(metadata, applicant_id, expected_assignment_id):
        return False
    operation = (operation_id or "").strip()
    held = metadata.get("seat_exit_assignment_id")
    held_op = metadata.get("seat_exit_operation_id")
    if isinstance(held, str) and held:
        return bool(
            operation
            and held == expected_assignment_id
            and isinstance(held_op, str)
            and held_op == operation
        )
    metadata["seat_exit_assignment_id"] = expected_assignment_id
    if operation:
        metadata["seat_exit_operation_id"] = operation
    else:
        metadata.pop("seat_exit_operation_id", None)
    return True


def release_seat_exit(
    metadata: dict,
    *,
    expected_assignment_id: str,
    operation_id: str,
) -> bool:
    """Drop this operation's exit hold. A different hold is left untouched."""
    held = metadata.get("seat_exit_assignment_id")
    if not isinstance(held, str) or not held:
        return True
    if held != expected_assignment_id:
        return False
    held_op = metadata.get("seat_exit_operation_id")
    operation = operation_id.strip()
    if isinstance(held_op, str) and held_op and operation and held_op != operation:
        return False
    metadata.pop("seat_exit_assignment_id", None)
    metadata.pop("seat_exit_operation_id", None)
    return True


def single_offer_clear_allowed(metadata: dict, expected_assignment_id: str | None) -> bool:
    """True when the single-seat offer may be deleted for this exit.

    No expected id keeps the previous unconditional clear. A newer live
    assignment, or an offer bound to a different assignment, stays.
    """
    expected = (expected_assignment_id or "").strip()
    if not expected:
        return True
    live = metadata.get("assignment_id")
    if isinstance(live, str) and live and live != expected:
        return False
    offer = metadata.get("seat_release_offer")
    if not isinstance(offer, dict):
        return True
    offer_assignment = offer.get("assignment_id")
    return not (
        isinstance(offer_assignment, str) and offer_assignment and offer_assignment != expected
    )


def _offer_matches(metadata: dict, applicant_id: str, expected_assignment_id: str) -> bool:
    offer = metadata.get("seat_release_offer")
    if not isinstance(offer, dict):
        return False
    return (
        offer.get("applicant_id") == applicant_id
        and offer.get("assignment_id") == expected_assignment_id
    )
