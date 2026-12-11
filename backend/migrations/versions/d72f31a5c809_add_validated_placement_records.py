"""add validated placement records

Revision ID: d72f31a5c809
Revises: 9c82d1f6a4b7
Create Date: 2026-12-11 13:50:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d72f31a5c809"
down_revision: Union[str, None] = "9c82d1f6a4b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "uq_students_student_number_ci",
        "students",
        [sa.text("lower(student_number)")],
        unique=True,
    )
    op.alter_column(
        "students",
        "full_name",
        existing_type=sa.String(length=200),
        nullable=True,
    )
    op.create_table(
        "imported_placement_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_file_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=True),
        sa.Column("student_number", sa.String(length=80), nullable=True),
        sa.Column("source_sheet", sa.String(length=255), nullable=False),
        sa.Column("source_row_number", sa.Integer(), nullable=False),
        sa.Column("classification", sa.String(length=32), nullable=False),
        sa.Column("raw_data", sa.JSON(), nullable=False),
        sa.Column("normalized_data", sa.JSON(), nullable=False),
        sa.Column("validation_reasons", sa.JSON(), nullable=False),
        sa.Column("reviewed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "classification IN ('valid', 'invalid', 'requires_clarification')",
            name="ck_imported_records_classification",
        ),
        sa.CheckConstraint(
            "source_row_number > 0",
            name="ck_imported_records_source_row_positive",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_file_id"], ["uploaded_files.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["student_id"], ["students.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "uploaded_file_id",
            "source_sheet",
            "source_row_number",
            name="uq_imported_records_upload_sheet_row",
        ),
    )
    op.create_index(
        "ix_imported_records_classification",
        "imported_placement_records",
        ["classification"],
        unique=False,
    )
    op.create_index(
        "ix_imported_records_student_id",
        "imported_placement_records",
        ["student_id"],
        unique=False,
    )
    op.create_index(
        "ix_imported_records_upload_classification",
        "imported_placement_records",
        ["uploaded_file_id", "classification"],
        unique=False,
    )
    op.add_column(
        "data_validation_issues",
        sa.Column("record_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "data_validation_issues",
        sa.Column("source_sheet", sa.String(length=255), nullable=True),
    )
    op.create_foreign_key(
        "fk_data_validation_issues_record_id_imported_placement_records",
        "data_validation_issues",
        "imported_placement_records",
        ["record_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_data_validation_issues_record_id",
        "data_validation_issues",
        ["record_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_data_validation_issues_record_id",
        table_name="data_validation_issues",
    )
    op.drop_constraint(
        "fk_data_validation_issues_record_id_imported_placement_records",
        "data_validation_issues",
        type_="foreignkey",
    )
    op.drop_column("data_validation_issues", "source_sheet")
    op.drop_column("data_validation_issues", "record_id")
    op.drop_index(
        "ix_imported_records_upload_classification",
        table_name="imported_placement_records",
    )
    op.drop_index(
        "ix_imported_records_student_id",
        table_name="imported_placement_records",
    )
    op.drop_index(
        "ix_imported_records_classification",
        table_name="imported_placement_records",
    )
    op.drop_table("imported_placement_records")
    op.alter_column(
        "students",
        "full_name",
        existing_type=sa.String(length=200),
        nullable=False,
    )
    op.drop_index("uq_students_student_number_ci", table_name="students")
