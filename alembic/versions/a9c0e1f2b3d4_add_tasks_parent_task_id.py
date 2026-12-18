"""add tasks.parent_task_id and copy it out of the metadata blob

Parent links used to live at metadata.parent_task_id. The column is the
source of truth. Existing JSON values are copied, then the key is removed
so a later write does not keep two copies.

Revision ID: a9c0e1f2b3d4
Revises: e6f7a8b9c0d1
Create Date: 2026-12-17 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a9c0e1f2b3d4"
down_revision: str | None = "e6f7a8b9c0d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("parent_task_id", sa.String(), nullable=True))
    op.create_index("ix_tasks_parent_task_id", "tasks", ["parent_task_id"])
    op.execute(
        """
        UPDATE tasks
        SET parent_task_id = NULLIF(metadata->>'parent_task_id', '')
        WHERE parent_task_id IS NULL
          AND metadata ? 'parent_task_id'
        """
    )
    op.execute(
        """
        UPDATE tasks
        SET metadata = metadata - 'parent_task_id'
        WHERE metadata ? 'parent_task_id'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE tasks
        SET metadata = jsonb_set(
            COALESCE(metadata, '{}'::jsonb),
            '{parent_task_id}',
            to_jsonb(parent_task_id),
            true
        )
        WHERE parent_task_id IS NOT NULL
        """
    )
    op.drop_index("ix_tasks_parent_task_id", table_name="tasks")
    op.drop_column("tasks", "parent_task_id")
