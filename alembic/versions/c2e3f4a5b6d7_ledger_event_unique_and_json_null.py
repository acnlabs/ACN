"""Ledger channel-event uniqueness, account, and JSON-null receipts.

Adds ``account_identifier`` and ``channel_event_id`` to
``ledger_entries``. A consumable channel event may settle only one
order: the partial unique index rejects a second row with the same
non-null event id. Historical JSON ``null`` receipt payloads are
rewritten to SQL NULL so the timeout update can match them.

Does not rewrite ``f8a9b0c1d2e3`` or ``b1d2e3f4a5c6``.

Revision ID: c2e3f4a5b6d7
Revises: b1d2e3f4a5c6
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c2e3f4a5b6d7"
down_revision: str | None = "b1d2e3f4a5c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ledger_entries",
        sa.Column("account_identifier", sa.String(), nullable=True),
    )
    op.add_column(
        "ledger_entries",
        sa.Column("channel_event_id", sa.String(), nullable=True),
    )
    op.create_index(
        "ix_ledger_entries_account_identifier",
        "ledger_entries",
        ["account_identifier"],
    )
    op.create_index(
        "uq_ledger_entries_channel_event_id",
        "ledger_entries",
        ["channel_event_id"],
        unique=True,
        postgresql_where=sa.text("channel_event_id IS NOT NULL"),
    )
    op.execute(
        sa.text(
            "UPDATE ledger_entries SET receipt_payload = NULL "
            "WHERE receipt_payload = 'null'::jsonb"
        )
    )
    op.execute(
        sa.text(
            "UPDATE ledger_entries SET recovery_intent = NULL "
            "WHERE recovery_intent = 'null'::jsonb"
        )
    )


def downgrade() -> None:
    op.drop_index(
        "uq_ledger_entries_channel_event_id",
        table_name="ledger_entries",
    )
    op.drop_index(
        "ix_ledger_entries_account_identifier",
        table_name="ledger_entries",
    )
    op.drop_column("ledger_entries", "channel_event_id")
    op.drop_column("ledger_entries", "account_identifier")
