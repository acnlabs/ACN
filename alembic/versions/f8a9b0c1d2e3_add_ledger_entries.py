"""Add the ACN general ledger table.

ADR-0017 Decision 7. One row is one channel occurrence, not a balance.
``idempotency_key`` is unique and, for settlement rows, is the same
value as ``settlement_outbox.event_id``. It is not a foreign key: a
channel receipt can be parked before the outbox row exists.

``status`` keeps the two pending-confirmation clocks apart.
``awaiting_receipt`` means the receipt has not arrived.
``receipt_unfilled`` means the receipt has arrived and has not been
backfilled. A single ``pending`` value is intentionally absent.

``custody_account_id`` is nullable and has no foreign key. This
repository has no custody-account table.

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "f8a9b0c1d2e3"
down_revision: str | None = "e7f8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "idempotency_key",
            sa.String(),
            nullable=False,
            comment="Shared with settlement_outbox.event_id for settlement rows.",
        ),
        sa.Column(
            "channel",
            sa.String(length=32),
            nullable=False,
            comment="stripe | paypal | backend_credits | on_chain",
        ),
        sa.Column(
            "direction",
            sa.String(length=16),
            nullable=False,
            comment="credit | debit. Amount is non-negative.",
        ),
        sa.Column(
            "amount",
            sa.String(length=64),
            nullable=False,
            comment="Occurrence amount as a decimal string. Not a balance.",
        ),
        sa.Column("amount_unit", sa.String(length=32), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            comment=(
                "awaiting_receipt | receipt_unfilled | succeeded | failed | suspended"
            ),
        ),
        sa.Column(
            "custody_account_id",
            sa.String(),
            nullable=True,
            comment="Opaque custody identifier. No custody-account table yet.",
        ),
        sa.Column("payment_task_id", sa.String(), nullable=True),
        sa.Column("billing_transaction_id", sa.String(), nullable=True),
        sa.Column("task_id", sa.String(), nullable=True),
        sa.Column(
            "channel_target_ref",
            sa.Text(),
            nullable=True,
            comment="On-chain contract or address. Not a custody account.",
        ),
        sa.Column("receipt_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("recovery_intent", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("backfilled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_ledger_entries_idempotency_key"),
        sa.CheckConstraint(
            "channel IN ('stripe', 'paypal', 'backend_credits', 'on_chain')",
            name="ck_ledger_entries_channel",
        ),
        sa.CheckConstraint(
            "direction IN ('credit', 'debit')",
            name="ck_ledger_entries_direction",
        ),
        sa.CheckConstraint(
            "status IN ("
            "'awaiting_receipt', 'receipt_unfilled', 'succeeded', 'failed', 'suspended'"
            ")",
            name="ck_ledger_entries_status",
        ),
    )
    op.create_index("ix_ledger_entries_channel", "ledger_entries", ["channel"])
    op.create_index(
        "ix_ledger_entries_pending_created",
        "ledger_entries",
        ["created_at"],
        postgresql_where=sa.text("status IN ('awaiting_receipt', 'receipt_unfilled')"),
    )
    op.create_index("ix_ledger_entries_payment_task_id", "ledger_entries", ["payment_task_id"])
    op.create_index(
        "ix_ledger_entries_billing_transaction_id",
        "ledger_entries",
        ["billing_transaction_id"],
    )
    op.create_index("ix_ledger_entries_task_id", "ledger_entries", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_ledger_entries_channel", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_task_id", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_billing_transaction_id", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_payment_task_id", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_pending_created", table_name="ledger_entries")
    op.drop_table("ledger_entries")
