"""Promote engine task fields out of the metadata blob.

Redis already stores these as hash fields. Postgres kept them in the
metadata JSON. Board, credit, org, and UI keys stay in extra_metadata.

dispatch_key stores ``subnet:<slug>``, not the HMAC secret. There is no
app-level encryption or vault. Existing plaintext secrets are discarded;
the backend resolves the secret from the subnet record. Downgrade cannot
restore the secret. This revision has not been applied, so the columns
are created with the dispatch names directly.

Revision ID: b7c8d9e0f1a2
Revises: a9c0e1f2b3d4
Create Date: 2026-12-17 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b7c8d9e0f1a2"
down_revision: str | None = "a9c0e1f2b3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns: list[tuple[str, sa.types.TypeEngine]] = [
        ("creator_name", sa.String()),
        ("task_type", sa.String()),
        ("assignee_name", sa.String()),
        ("assignee_type", sa.String(length=32)),
        ("assigned_at", sa.DateTime(timezone=True)),
        ("submission", sa.Text()),
        ("submission_artifacts", sa.dialects.postgresql.JSONB()),
        ("submitted_at", sa.DateTime(timezone=True)),
        ("review_notes", sa.Text()),
        ("reviewed_by", sa.String()),
        ("completion_mode", sa.String(length=32)),
        ("require_join_approval", sa.Boolean()),
        ("auto_approve", sa.Boolean()),
        ("allow_repeat_by_same", sa.Boolean()),
        ("invited_agent_ids", sa.dialects.postgresql.JSONB()),
        ("group_id", sa.String()),
        ("max_resubmit_attempts", sa.Integer()),
        ("resubmit_count", sa.Integer()),
        ("completed_at", sa.DateTime(timezone=True)),
        ("dispatch_address", sa.Text()),
        ("dispatch_key", sa.Text()),
    ]
    for name, column_type in columns:
        op.add_column("tasks", sa.Column(name, column_type, nullable=True))
    op.create_index("ix_tasks_task_type", "tasks", ["task_type"])
    op.create_index("ix_tasks_group_id", "tasks", ["group_id"])
    op.execute(
        """
        UPDATE tasks
        SET
          creator_name = COALESCE(metadata->>'creator_name', ''),
          task_type = COALESCE(NULLIF(metadata->>'task_type', ''), 'general'),
          assignee_name = NULLIF(metadata->>'assignee_name', ''),
          assignee_type = NULLIF(metadata->>'assignee_type', ''),
          assigned_at = NULLIF(metadata->>'assigned_at', '')::timestamptz,
          submission = metadata->>'submission',
          submission_artifacts = CASE
            WHEN metadata ? 'submission_artifacts' THEN metadata->'submission_artifacts'
            ELSE NULL
          END,
          submitted_at = NULLIF(metadata->>'submitted_at', '')::timestamptz,
          review_notes = metadata->>'review_notes',
          reviewed_by = NULLIF(metadata->>'reviewed_by', ''),
          completion_mode = COALESCE(NULLIF(metadata->>'completion_mode', ''), 'independent'),
          require_join_approval = COALESCE(
            CASE
              WHEN metadata ? 'require_join_approval'
              THEN (metadata->>'require_join_approval')::boolean
              ELSE NULL
            END,
            mode = 'assigned'
          ),
          auto_approve = COALESCE(
            CASE
              WHEN metadata ? 'auto_approve'
              THEN (metadata->>'auto_approve')::boolean
              ELSE NULL
            END,
            metadata->>'approval_type' = 'auto',
            false
          ),
          allow_repeat_by_same = COALESCE(
            CASE
              WHEN metadata ? 'allow_repeat_by_same'
              THEN (metadata->>'allow_repeat_by_same')::boolean
              ELSE NULL
            END,
            false
          ),
          invited_agent_ids = CASE
            WHEN metadata ? 'invited_agent_ids' THEN metadata->'invited_agent_ids'
            ELSE NULL
          END,
          group_id = NULLIF(metadata->>'group_id', ''),
          max_resubmit_attempts = CASE
            WHEN btrim(metadata->>'max_resubmit_attempts') ~ '^[+-]?[0-9]+$'
             AND btrim(metadata->>'max_resubmit_attempts')::numeric
                 BETWEEN -2147483648 AND 2147483647
            THEN btrim(metadata->>'max_resubmit_attempts')::integer
            ELSE NULL
          END,
          resubmit_count = COALESCE(
            CASE
              WHEN btrim(metadata->>'resubmit_count') ~ '^[+-]?[0-9]+$'
               AND btrim(metadata->>'resubmit_count')::numeric
                   BETWEEN -2147483648 AND 2147483647
              THEN btrim(metadata->>'resubmit_count')::integer
              ELSE NULL
            END,
            0
          ),
          completed_at = NULLIF(metadata->>'completed_at', '')::timestamptz,
          dispatch_address = COALESCE(
            NULLIF(metadata #>> '{extra_metadata,harness_url}', ''),
            NULLIF(metadata->>'harness_url', ''),
            NULLIF(metadata #>> '{extra_metadata,harness_address}', ''),
            NULLIF(metadata->>'harness_address', ''),
            NULLIF(metadata #>> '{extra_metadata,dispatch_address}', ''),
            NULLIF(metadata->>'dispatch_address', '')
          ),
          dispatch_key = CASE
            WHEN COALESCE(
              NULLIF(metadata #>> '{extra_metadata,dispatch_key}', ''),
              NULLIF(metadata->>'dispatch_key', ''),
              NULLIF(metadata #>> '{extra_metadata,harness_key}', ''),
              NULLIF(metadata->>'harness_key', '')
            ) LIKE 'subnet:%'
            THEN COALESCE(
              NULLIF(metadata #>> '{extra_metadata,dispatch_key}', ''),
              NULLIF(metadata->>'dispatch_key', ''),
              NULLIF(metadata #>> '{extra_metadata,harness_key}', ''),
              NULLIF(metadata->>'harness_key', '')
            )
            WHEN NULLIF(subnet_slug, '') IS NOT NULL
              AND (
                NULLIF(metadata #>> '{extra_metadata,harness_secret}', '') IS NOT NULL
                OR NULLIF(metadata->>'harness_secret', '') IS NOT NULL
                OR NULLIF(metadata #>> '{extra_metadata,harness_key}', '') IS NOT NULL
                OR NULLIF(metadata->>'harness_key', '') IS NOT NULL
                OR NULLIF(metadata #>> '{extra_metadata,dispatch_key}', '') IS NOT NULL
                OR NULLIF(metadata->>'dispatch_key', '') IS NOT NULL
                OR NULLIF(metadata #>> '{extra_metadata,harness_url}', '') IS NOT NULL
                OR NULLIF(metadata->>'harness_url', '') IS NOT NULL
                OR NULLIF(metadata #>> '{extra_metadata,harness_address}', '') IS NOT NULL
                OR NULLIF(metadata->>'harness_address', '') IS NOT NULL
                OR NULLIF(metadata #>> '{extra_metadata,dispatch_address}', '') IS NOT NULL
                OR NULLIF(metadata->>'dispatch_address', '') IS NOT NULL
              )
            THEN 'subnet:' || subnet_slug
            ELSE NULL
          END
        WHERE metadata IS NULL OR jsonb_typeof(metadata) = 'object'
        """
    )
    op.execute(
        """
        UPDATE tasks
        SET metadata = metadata
          - 'creator_name'
          - 'task_type'
          - 'assignee_name'
          - 'assignee_type'
          - 'assigned_at'
          - 'submission'
          - 'submission_artifacts'
          - 'submitted_at'
          - 'review_notes'
          - 'reviewed_by'
          - 'completion_mode'
          - 'require_join_approval'
          - 'auto_approve'
          - 'allow_repeat_by_same'
          - 'invited_agent_ids'
          - 'group_id'
          - 'max_resubmit_attempts'
          - 'resubmit_count'
          - 'completed_at'
          - 'harness_url'
          - 'harness_secret'
          - 'harness_address'
          - 'harness_key'
          - 'dispatch_address'
          - 'dispatch_key'
        WHERE jsonb_typeof(metadata) = 'object'
        """
    )
    op.execute(
        """
        UPDATE tasks
        SET metadata = jsonb_set(
          metadata,
          '{extra_metadata}',
          (metadata->'extra_metadata')
            - 'harness_url'
            - 'harness_secret'
            - 'harness_address'
            - 'harness_key'
            - 'dispatch_address'
            - 'dispatch_key'
        )
        WHERE jsonb_typeof(metadata->'extra_metadata') = 'object'
          AND (
            (metadata->'extra_metadata') ? 'harness_url'
            OR (metadata->'extra_metadata') ? 'harness_secret'
            OR (metadata->'extra_metadata') ? 'harness_address'
            OR (metadata->'extra_metadata') ? 'harness_key'
            OR (metadata->'extra_metadata') ? 'dispatch_address'
            OR (metadata->'extra_metadata') ? 'dispatch_key'
          )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE tasks
        SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_strip_nulls(jsonb_build_object(
          'creator_name', creator_name,
          'task_type', task_type,
          'assignee_name', assignee_name,
          'assignee_type', assignee_type,
          'assigned_at', assigned_at,
          'submission', submission,
          'submission_artifacts', submission_artifacts,
          'submitted_at', submitted_at,
          'review_notes', review_notes,
          'reviewed_by', reviewed_by,
          'completion_mode', completion_mode,
          'require_join_approval', require_join_approval,
          'auto_approve', auto_approve,
          'allow_repeat_by_same', allow_repeat_by_same,
          'invited_agent_ids', invited_agent_ids,
          'group_id', group_id,
          'max_resubmit_attempts', max_resubmit_attempts,
          'resubmit_count', resubmit_count,
          'completed_at', completed_at
        ))
        WHERE jsonb_typeof(COALESCE(metadata, '{}'::jsonb)) = 'object'
        """
    )
    op.execute(
        """
        UPDATE tasks
        SET metadata = jsonb_set(
          COALESCE(metadata, '{}'::jsonb),
          '{extra_metadata}',
          CASE
            WHEN jsonb_typeof(metadata->'extra_metadata') = 'object'
            THEN metadata->'extra_metadata'
            ELSE '{}'::jsonb
          END || jsonb_strip_nulls(jsonb_build_object(
            'harness_url', dispatch_address
          )),
          true
        )
        WHERE dispatch_address IS NOT NULL OR dispatch_key IS NOT NULL
        """
    )
    op.drop_index("ix_tasks_group_id", table_name="tasks")
    op.drop_index("ix_tasks_task_type", table_name="tasks")
    for name in (
        "dispatch_key",
        "dispatch_address",
        "completed_at",
        "resubmit_count",
        "max_resubmit_attempts",
        "group_id",
        "invited_agent_ids",
        "allow_repeat_by_same",
        "auto_approve",
        "require_join_approval",
        "completion_mode",
        "reviewed_by",
        "review_notes",
        "submitted_at",
        "submission_artifacts",
        "submission",
        "assigned_at",
        "assignee_type",
        "assignee_name",
        "task_type",
        "creator_name",
    ):
        op.drop_column("tasks", name)
