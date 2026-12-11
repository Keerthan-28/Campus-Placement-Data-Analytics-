"""add durable agent workflow state

Revision ID: a9d2f6c4b8e1
Revises: e4b7c091f36a
Create Date: 2026-12-11 16:54:45.319+05:30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a9d2f6c4b8e1"
down_revision: Union[str, None] = "d72f31a5c809"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "workflow_executions",
        sa.Column("uploaded_file_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("current_stage", sa.String(length=80), nullable=True),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("column_mappings", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("available_attributes", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("missing_attributes", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("validation_results", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column(
            "accepted_record_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "workflow_executions",
        sa.Column(
            "rejected_record_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column("error_details", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "workflow_executions",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.alter_column(
        "workflow_executions",
        "started_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=True,
        server_default=None,
    )
    op.create_foreign_key(
        "fk_workflow_executions_uploaded_file_id",
        "workflow_executions",
        "uploaded_files",
        ["uploaded_file_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_workflow_executions_uploaded_file",
        "workflow_executions",
        ["uploaded_file_id"],
    )
    op.create_check_constraint(
        "ck_workflow_accepted_nonnegative",
        "workflow_executions",
        "accepted_record_count >= 0",
    )
    op.create_check_constraint(
        "ck_workflow_rejected_nonnegative",
        "workflow_executions",
        "rejected_record_count >= 0",
    )
    op.create_check_constraint(
        "ck_workflow_retries_nonnegative",
        "workflow_executions",
        "retry_count >= 0",
    )
    op.drop_index("ix_workflow_executions_started_at", table_name="workflow_executions")
    op.create_index(
        "ix_workflow_executions_status_updated",
        "workflow_executions",
        ["status", "updated_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_workflow_executions_status_updated",
        table_name="workflow_executions",
    )
    op.create_index(
        "ix_workflow_executions_started_at",
        "workflow_executions",
        ["started_at"],
        unique=False,
    )
    op.drop_constraint(
        "ck_workflow_retries_nonnegative",
        "workflow_executions",
        type_="check",
    )
    op.drop_constraint(
        "ck_workflow_rejected_nonnegative",
        "workflow_executions",
        type_="check",
    )
    op.drop_constraint(
        "ck_workflow_accepted_nonnegative",
        "workflow_executions",
        type_="check",
    )
    op.drop_constraint(
        "uq_workflow_executions_uploaded_file",
        "workflow_executions",
        type_="unique",
    )
    op.drop_constraint(
        "fk_workflow_executions_uploaded_file_id",
        "workflow_executions",
        type_="foreignkey",
    )
    op.alter_column(
        "workflow_executions",
        "started_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )
    op.drop_column("workflow_executions", "created_at")
    op.drop_column("workflow_executions", "error_details")
    op.drop_column("workflow_executions", "retry_count")
    op.drop_column("workflow_executions", "rejected_record_count")
    op.drop_column("workflow_executions", "accepted_record_count")
    op.drop_column("workflow_executions", "validation_results")
    op.drop_column("workflow_executions", "missing_attributes")
    op.drop_column("workflow_executions", "available_attributes")
    op.drop_column("workflow_executions", "column_mappings")
    op.drop_column("workflow_executions", "current_stage")
    op.drop_column("workflow_executions", "uploaded_file_id")
