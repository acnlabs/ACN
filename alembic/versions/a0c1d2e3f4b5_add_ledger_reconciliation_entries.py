"""Add matched ledger reconciliation rows.

ADR-0017 Decision 15. A row is written only when a business ledger
entry matches the channel's authoritative record. Mismatches are not
stored here; they go through the wallet dispute path.

``ledger_entries`` has no ``account_identifier`` column, so this
table keeps that field nullable. Pairing uses the ledger columns
``channel``, ``idempotency_key``, ``payment_task_id``, and
``channel_target_ref``. This is not a channel registry.

Revision ID: a0c1d2e3f4b5
Revises: f8a9b0c1d2e3
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a0c1d2e3f4b5"
down_revision: str | None = "f8a9b0c1d2e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ledger_reconciliation_entries",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "entry_id",
            sa.String(),
            nullable=False,
            comment="Ledger idempotency key of the matched occurrence.",
        ),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("channel_reference", sa.Text(), nullable=False),
        sa.Column("matched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "account_identifier",
            sa.String(),
            nullable=True,
            comment="Binding account when known. Ledger rows do not store one.",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ledger_reconciliation_entries_channel_account_matched",
        "ledger_reconciliation_entries",
        ["channel", "account_identifier", "matched_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ledger_reconciliation_entries_channel_account_matched",
        table_name="ledger_reconciliation_entries",
    )
    op.drop_table("ledger_reconciliation_entries")
