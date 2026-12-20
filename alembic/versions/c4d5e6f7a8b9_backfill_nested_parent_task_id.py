"""Copy nested extra_metadata.parent_task_id onto the parent column.

The first parent-column migration only copied metadata.parent_task_id.
Labs rows that stored the parent under extra_metadata were left empty.
This revision copies that nested value, then removes both leftover keys.

Revision ID: c4d5e6f7a8b9
Revises: e8f9a0b1c2d3
Create Date: 2026-12-20 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4d5e6f7a8b9"
down_revision: str | None = "e8f9a0b1c2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE tasks
        SET parent_task_id = NULLIF(
            metadata->'extra_metadata'->>'parent_task_id',
            ''
        )
        WHERE parent_task_id IS NULL
          AND metadata->'extra_metadata' ? 'parent_task_id'
        """
    )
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
    op.execute(
        """
        UPDATE tasks
        SET metadata = jsonb_set(
            metadata,
            '{extra_metadata}',
            (metadata->'extra_metadata') - 'parent_task_id',
            true
        )
        WHERE metadata->'extra_metadata' ? 'parent_task_id'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE tasks
        SET metadata = jsonb_set(
            COALESCE(metadata, '{}'::jsonb),
            '{extra_metadata,parent_task_id}',
            to_jsonb(parent_task_id),
            true
        )
        WHERE parent_task_id IS NOT NULL
        """
    )
