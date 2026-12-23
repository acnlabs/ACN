"""Add settlement_outbox.claim_version lease generation.

Each claim_batch increment gives the worker a token it must echo on
mark_done / mark_retry / mark_dead / update_step_status. Sweeping a
stuck paying row also increments the token so a timed-out handler
cannot overwrite the next owner's result.

Revision ID: e9f0a1b2c3d4
Revises: d7e8f9a0b1c2
Create Date: 2026-12-23 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e9f0a1b2c3d4"
down_revision: str | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "settlement_outbox",
        sa.Column(
            "claim_version",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("settlement_outbox", "claim_version")
