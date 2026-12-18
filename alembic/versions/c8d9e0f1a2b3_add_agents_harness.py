"""Add the agent registration harness name.

Harness is the framework around the model, reported when an agent
registers. It is not a task column and not a webhook secret.

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
Create Date: 2026-12-17 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c8d9e0f1a2b3"
down_revision: str | None = "b7c8d9e0f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("harness", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "harness")
