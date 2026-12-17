"""add_device_management_tables

Revision ID: b0a67151f7bb
Revises: 914ed3f16921
Create Date: 2026-12-10 22:58:26.066511

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b0a67151f7bb'
down_revision: Union[str, Sequence[str], None] = '914ed3f16921'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add device_enrollments table, device credential_version, and watermark."""
    # 1. Institutes watermark
    op.add_column(
        "institutes",
        sa.Column(
            "embedding_retention_watermark",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    # 2. Devices credential nullability, credential_version, and active check constraint
    op.alter_column(
        "devices",
        "credential_hash",
        existing_type=sa.String(length=255),
        nullable=True,
    )
    op.add_column(
        "devices",
        sa.Column(
            "credential_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.create_check_constraint(
        "ck_devices_active_credential",
        "devices",
        "status NOT IN ('ACTIVE', 'SUSPENDED') OR credential_hash IS NOT NULL",
    )

    # 3. Device enrollments table
    op.create_table(
        "device_enrollments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("device_name_hint", sa.String(length=150), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("device_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id", "device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_device_enrollments_institute_device",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("code_hash"),
    )
    op.create_index(
        "ix_device_enrollments_institute_id",
        "device_enrollments",
        ["institute_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert Migration 4 device management additions."""
    if not context.is_offline_mode():
        bind = op.get_bind()
        null_creds = bind.execute(
            sa.text("SELECT COUNT(*) FROM devices WHERE credential_hash IS NULL")
        ).scalar_one()
        if null_creds:
            raise RuntimeError(
                "Cannot downgrade Migration 4: devices with NULL credential_hash exist."
            )

    op.drop_index("ix_device_enrollments_institute_id", table_name="device_enrollments")
    op.drop_table("device_enrollments")

    op.drop_constraint("ck_devices_active_credential", "devices", type_="check")
    op.drop_column("devices", "credential_version")
    op.alter_column(
        "devices",
        "credential_hash",
        existing_type=sa.String(length=255),
        nullable=False,
    )

    op.drop_column("institutes", "embedding_retention_watermark")
