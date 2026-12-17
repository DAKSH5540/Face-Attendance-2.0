"""add_device_attendance_acks

Revision ID: d7e2f4a9c1b0
Revises: c4d9e8a1b2f3
Create Date: 2026-12-12 16:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d7e2f4a9c1b0"
down_revision: Union[str, Sequence[str], None] = "c4d9e8a1b2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create device_attendance_acks ledger table for durable device event acknowledgements."""
    op.create_table(
        "device_attendance_acks",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("client_event_id", sa.String(length=128), nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=64), nullable=False),
        sa.Column("attendance_id", sa.Integer(), nullable=True),
        sa.Column("payload_digest", sa.String(length=64), nullable=False),
        sa.Column(
            "ack_at_utc",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome IN ('CREATED', 'DUPLICATE_EVENT', 'ALREADY_MARKED_TODAY', 'INVALID_STUDENT', 'INVALID_TIMESTAMP')",
            name="ck_device_attendance_acks_outcome",
        ),
        sa.ForeignKeyConstraint(
            ["attendance_id"],
            ["attendance.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id", "device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_device_attendance_acks_institute_device",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "institute_id",
            "client_event_id",
            name="uq_device_attendance_acks_institute_client_event",
        ),
    )
    op.create_index(
        "ix_device_attendance_acks_institute_ack_at",
        "device_attendance_acks",
        ["institute_id", "ack_at_utc"],
        unique=False,
    )
    op.create_index(
        "ix_device_attendance_acks_device_ack_at",
        "device_attendance_acks",
        ["device_id", "ack_at_utc"],
        unique=False,
    )


def downgrade() -> None:
    """Drop device_attendance_acks ledger table."""
    op.drop_index(
        "ix_device_attendance_acks_device_ack_at",
        table_name="device_attendance_acks",
    )
    op.drop_index(
        "ix_device_attendance_acks_institute_ack_at",
        table_name="device_attendance_acks",
    )
    op.drop_table("device_attendance_acks")
