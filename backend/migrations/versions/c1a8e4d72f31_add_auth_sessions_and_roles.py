"""add server-side auth sessions and built-in roles

Revision ID: c1a8e4d72f31
Revises: 8fd116b18d90
Create Date: 2026-12-11 12:48:49.939+05:30
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c1a8e4d72f31"
down_revision: Union[str, None] = "8fd116b18d90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_ROLES = (
    ("administrator", "Manage users, role assignments, permissions, and audit information"),
    ("placement_staff", "Upload datasets and access dashboards, predictions, and requirements"),
    ("authorized_reviewer", "Review ambiguous records and validation issues and approve requirements"),
)


def upgrade() -> None:
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        "ix_auth_sessions_user_expires", "auth_sessions", ["user_id", "expires_at"], unique=False
    )

    roles = sa.table(
        "roles",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String(length=80)),
        sa.column("description", sa.String(length=250)),
    )
    op.bulk_insert(
        roles,
        [
            {
                "id": uuid.uuid5(uuid.NAMESPACE_URL, f"campus-placement-role:{name}"),
                "name": name,
                "description": description,
            }
            for name, description in _ROLES
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_auth_sessions_user_expires", table_name="auth_sessions")
    op.drop_table("auth_sessions")
    op.execute(
        sa.text(
            "DELETE FROM roles WHERE name IN "
            "('administrator', 'placement_staff', 'authorized_reviewer')"
        )
    )
