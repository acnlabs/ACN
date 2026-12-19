"""Add the payment channel binding registration table.

ADR-0017 Decision 14. Each row is one bound payment channel: an
account reference for an agent, not a balance. ``channel_type`` is an
open string so a new channel is an insert. ``reconciliation_period``
is an opaque placeholder and may be NULL. This migration does not
create a reconciliation job.

Revision ID: e7f8a9b0c1d2
Revises: c8d9e0f1a2b3
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7f8a9b0c1d2"
down_revision: str | None = "c8d9e0f1a2b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payment_channel_bindings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column(
            "channel_type",
            sa.String(),
            nullable=False,
            comment="Open channel name. Not a closed database enum.",
        ),
        sa.Column(
            "account_identifier",
            sa.String(),
            nullable=False,
            comment="Caller-supplied account reference. Not a balance.",
        ),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column(
            "reconciliation_period",
            sa.String(),
            nullable=True,
            comment="Caller-supplied placeholder. No duration is implied.",
        ),
        sa.Column(
            "status",
            sa.String(),
            nullable=False,
            server_default="active",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_payment_channel_bindings_agent_id",
        "payment_channel_bindings",
        ["agent_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_payment_channel_bindings_agent_id",
        table_name="payment_channel_bindings",
    )
    op.drop_table("payment_channel_bindings")
