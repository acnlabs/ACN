"""Expand the ledger channel CHECK to alipay and google_pay.

The original ``ck_ledger_entries_channel`` listed stripe, paypal,
backend_credits, and on_chain. ACT 2.0, ACP, and UCP now write
alipay and google_pay rows. This revision replaces the constraint
in place. The payment-channel registry ``channel_type`` stays an
open string.

Revision ID: b1d2e3f4a5c6
Revises: a0c1d2e3f4b5
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "b1d2e3f4a5c6"
down_revision: str | None = "a0c1d2e3f4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHANNEL_CHECK = (
    "channel IN ('stripe', 'paypal', 'backend_credits', 'on_chain', 'alipay', 'google_pay')"
)
_PREVIOUS_CHANNEL_CHECK = "channel IN ('stripe', 'paypal', 'backend_credits', 'on_chain')"


def upgrade() -> None:
    op.drop_constraint(
        "ck_ledger_entries_channel",
        "ledger_entries",
        type_="check",
    )
    op.create_check_constraint(
        "ck_ledger_entries_channel",
        "ledger_entries",
        _CHANNEL_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_ledger_entries_channel",
        "ledger_entries",
        type_="check",
    )
    op.create_check_constraint(
        "ck_ledger_entries_channel",
        "ledger_entries",
        _PREVIOUS_CHANNEL_CHECK,
    )
