"""add_student_metadata_sync

Revision ID: c4d9e8a1b2f3
Revises: b0a67151f7bb
Create Date: 2026-12-11 22:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c4d9e8a1b2f3"
down_revision: Union[str, Sequence[str], None] = "b0a67151f7bb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add student_retention_watermark to institutes and create student_sync_changes."""
    op.add_column(
        "institutes",
        sa.Column(
            "student_retention_watermark",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.create_table(
        "student_sync_changes",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("change_type", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "change_type IN ('UPSERT', 'DELETE')",
            name="ck_student_sync_changes_type",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_student_sync_cursor",
        "student_sync_changes",
        ["institute_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_student_sync_created_at",
        "student_sync_changes",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert Migration 5 student metadata synchronization additions."""
    op.drop_index("ix_student_sync_created_at", table_name="student_sync_changes")
    op.drop_index("ix_student_sync_cursor", table_name="student_sync_changes")
    op.drop_table("student_sync_changes")
    op.drop_column("institutes", "student_retention_watermark")
