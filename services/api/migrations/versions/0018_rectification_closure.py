"""add corrective-action closure tables (rectification tasks, evidence, gap hints, re-inspections)

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rectification_tasks",
        sa.Column("id", sa.String(96), primary_key=True),
        sa.Column("organization_id", sa.String(64), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("case_id", sa.String(64), sa.ForeignKey("cases.id"), nullable=False),
        sa.Column("source_ref", sa.String(120), nullable=False),
        sa.Column("source_kind", sa.String(24), nullable=False),
        sa.Column("issue_key", sa.String(160), nullable=True),
        sa.Column("requirement_items", sa.JSON(), nullable=False),
        sa.Column("responsible_subject", sa.String(255), nullable=False),
        sa.Column("responsible_name", sa.String(160), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("escalation_level", sa.Integer(), nullable=False),
        sa.Column("recurrence_of", sa.String(96), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("dispatch_decided_by", sa.String(255), nullable=True),
        sa.Column("dispatch_decided_at", sa.DateTime(), nullable=True),
        sa.Column("dispatch_digest", sa.String(64), nullable=True),
        sa.Column("dispatch_signature", sa.String(128), nullable=True),
        sa.Column("dispatch_key_id", sa.String(80), nullable=True),
        sa.Column("accepted_by", sa.String(255), nullable=True),
        sa.Column("accepted_role", sa.String(40), nullable=True),
        sa.Column("accepted_at", sa.DateTime(), nullable=True),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("closure_digest", sa.String(64), nullable=True),
        sa.Column("closure_signature", sa.String(128), nullable=True),
        sa.Column("closure_key_id", sa.String(80), nullable=True),
        sa.Column("chain_head", sa.String(64), nullable=True),
    )
    op.create_index("ix_rectification_tasks_organization_id", "rectification_tasks", ["organization_id"])
    op.create_index("ix_rectification_tasks_project_id", "rectification_tasks", ["project_id"])
    op.create_index("ix_rectification_tasks_case_id", "rectification_tasks", ["case_id"])
    op.create_index("ix_rectification_tasks_issue_key", "rectification_tasks", ["issue_key"])
    op.create_index("ix_rectification_tasks_due_at", "rectification_tasks", ["due_at"])
    op.create_index("ix_rectification_tasks_status", "rectification_tasks", ["status"])
    op.create_index("ix_rectification_tasks_recurrence_of", "rectification_tasks", ["recurrence_of"])

    op.create_table(
        "rectification_evidence",
        sa.Column("id", sa.String(96), primary_key=True),
        sa.Column("task_id", sa.String(96), sa.ForeignKey("rectification_tasks.id"), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("media_sha256", sa.String(64), sa.ForeignKey("field_media.sha256"), nullable=False),
        sa.Column("storage_ref", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(80), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(), nullable=True),
        sa.Column("latitude", sa.Float(), nullable=True),
        sa.Column("longitude", sa.Float(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("submitted_by", sa.String(255), nullable=False),
        sa.Column("submitted_at", sa.DateTime(), nullable=False),
        sa.Column("prev_digest", sa.String(64), nullable=True),
        sa.Column("record_digest", sa.String(64), nullable=False),
    )
    op.create_index("ix_rectification_evidence_task_id", "rectification_evidence", ["task_id"])
    op.create_index("ix_rectification_evidence_media_sha256", "rectification_evidence", ["media_sha256"])
    op.create_index("ix_rectification_evidence_record_digest", "rectification_evidence", ["record_digest"])

    op.create_table(
        "rectification_gap_checks",
        sa.Column("id", sa.String(96), primary_key=True),
        sa.Column("task_id", sa.String(96), sa.ForeignKey("rectification_tasks.id"), nullable=False),
        sa.Column("evidence_digest", sa.String(64), nullable=False),
        sa.Column("result", sa.String(24), nullable=False),
        sa.Column("gaps", sa.JSON(), nullable=False),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("requested_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("prev_digest", sa.String(64), nullable=True),
        sa.Column("record_digest", sa.String(64), nullable=False),
    )
    op.create_index("ix_rectification_gap_checks_task_id", "rectification_gap_checks", ["task_id"])
    op.create_index("ix_rectification_gap_checks_evidence_digest", "rectification_gap_checks", ["evidence_digest"])

    op.create_table(
        "rectification_inspections",
        sa.Column("id", sa.String(96), primary_key=True),
        sa.Column("task_id", sa.String(96), sa.ForeignKey("rectification_tasks.id"), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("inspector_subject", sa.String(255), nullable=False),
        sa.Column("qualification_ref", sa.String(160), nullable=False),
        sa.Column("comments", sa.Text(), nullable=False),
        sa.Column("gap_check_id", sa.String(96), sa.ForeignKey("rectification_gap_checks.id"), nullable=False),
        sa.Column("gap_override_reason", sa.String(500), nullable=True),
        sa.Column("evidence_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("prev_digest", sa.String(64), nullable=True),
        sa.Column("record_digest", sa.String(64), nullable=False),
    )
    op.create_index("ix_rectification_inspections_task_id", "rectification_inspections", ["task_id"])
    op.create_index("ix_rectification_inspections_record_digest", "rectification_inspections", ["record_digest"])


def downgrade() -> None:
    op.drop_table("rectification_inspections")
    op.drop_table("rectification_gap_checks")
    op.drop_table("rectification_evidence")
    op.drop_table("rectification_tasks")
