"""add official account usernames

Revision ID: 9c82d1f6a4b7
Revises: e4b7c091f36a
Create Date: 2026-12-11 13:30:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9c82d1f6a4b7"
down_revision: Union[str, None] = "e4b7c091f36a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("username", sa.String(length=80), nullable=True))
    op.create_index(
        "uq_users_username_ci",
        "users",
        [sa.text("lower(username)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_users_username_ci", table_name="users")
    op.drop_column("users", "username")
