"""One consuming Google Pay debit per payment task.

A second full payment of the same order must not become another
succeeded debit. Suspended manual-review rows are outside this index
so the extra channel receipt can still be stored.

Revision ID: d7e8f9a0b1c2
Revises: c4d5e6f7a8b9
Create Date: 2026-12-22 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7e8f9a0b1c2"
down_revision: str | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PREDICATE = (
    "channel = 'google_pay' AND direction = 'debit' "
    "AND status IN ('awaiting_receipt', 'receipt_unfilled', 'succeeded') "
    "AND payment_task_id IS NOT NULL"
)


def upgrade() -> None:
    op.create_index(
        "uq_ledger_entries_one_google_pay_debit",
        "ledger_entries",
        ["payment_task_id"],
        unique=True,
        postgresql_where=sa.text(_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_ledger_entries_one_google_pay_debit",
        table_name="ledger_entries",
    )
