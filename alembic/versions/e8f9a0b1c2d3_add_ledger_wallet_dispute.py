"""Add wallet dispute body to ledger entries.

ADR-0017 Decision 16. The dispute body lives on ``ledger_entries.wallet_dispute``.
There is no separate dispute table. Payment tasks keep only a reference.

Revision ID: e8f9a0b1c2d3
Revises: c2e3f4a5b6d7
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e8f9a0b1c2d3"
down_revision: str | None = "c2e3f4a5b6d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ledger_entries",
        sa.Column("wallet_dispute", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("ledger_entries", "wallet_dispute")
