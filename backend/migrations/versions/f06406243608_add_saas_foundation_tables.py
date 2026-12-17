"""add_saas_foundation_tables

Revision ID: f06406243608
Revises: 2f9346e3a6fe
Create Date: 2026-12-09 11:01:24.954246

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f06406243608'
down_revision: Union[str, Sequence[str], None] = '2f9346e3a6fe'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create SaaS foundation tables (users, institutes, memberships, devices, audit_logs, embedding_sync_changes)."""
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column(
            "is_platform_super_admin",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "token_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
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
        sa.PrimaryKeyConstraint("id", name="pk_users"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "institutes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column(
            "timezone",
            sa.String(length=64),
            server_default=sa.text("'Asia/Kolkata'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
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
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'SUSPENDED')",
            name="ck_institutes_status",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["users.id"],
            name="fk_institutes_approved_by_users",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_institutes"),
    )
    op.create_index("ix_institutes_slug", "institutes", ["slug"], unique=True)
    op.create_index("ix_institutes_status", "institutes", ["status"], unique=False)

    op.create_table(
        "institute_memberships",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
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
            "role IN ('INSTITUTE_ADMIN', 'TEACHER', 'ATTENDANCE_OPERATOR', 'VIEWER')",
            name="ck_institute_memberships_role",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            name="fk_institute_memberships_institute_id_institutes",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_institute_memberships_user_id_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_institute_memberships"),
        sa.UniqueConstraint(
            "institute_id", "user_id", name="uq_institute_memberships_institute_user"
        ),
    )
    op.create_index(
        "ix_institute_memberships_institute_id",
        "institute_memberships",
        ["institute_id"],
        unique=False,
    )
    op.create_index(
        "ix_institute_memberships_user_id",
        "institute_memberships",
        ["user_id"],
        unique=False,
    )

    op.create_table(
        "devices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("device_name", sa.String(length=150), nullable=False),
        sa.Column("device_identifier", sa.String(length=128), nullable=False),
        sa.Column("credential_hash", sa.String(length=255), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REVOKED')",
            name="ck_devices_status",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_devices_created_by_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            name="fk_devices_institute_id_institutes",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_devices"),
        sa.UniqueConstraint("institute_id", "id", name="uq_devices_institute_id_id"),
        sa.UniqueConstraint(
            "institute_id", "device_identifier", name="uq_devices_institute_identifier"
        ),
    )
    op.create_index(
        "ix_devices_institute_id", "devices", ["institute_id"], unique=False
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=True),
        sa.Column("actor_user_id", sa.Integer(), nullable=True),
        sa.Column("actor_device_id", sa.Integer(), nullable=True),
        sa.Column("action", sa.String(length=100), nullable=False),
        sa.Column("entity_type", sa.String(length=100), nullable=False),
        sa.Column("entity_id", sa.String(length=64), nullable=True),
        sa.Column("metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor_device_id IS NULL OR institute_id IS NOT NULL",
            name="ck_audit_logs_device_requires_institute",
        ),
        sa.CheckConstraint(
            "actor_user_id IS NOT NULL OR actor_device_id IS NOT NULL",
            name="ck_audit_logs_actor_present",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_audit_logs_actor_user_id_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id", "actor_device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_audit_logs_institute_device",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            name="fk_audit_logs_institute_id_institutes",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_audit_logs"),
    )
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"], unique=False)
    op.create_index(
        "ix_audit_logs_created_at", "audit_logs", ["created_at"], unique=False
    )
    op.create_index(
        "ix_audit_logs_institute_id", "audit_logs", ["institute_id"], unique=False
    )

    op.create_table(
        "embedding_sync_changes",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("change_type", sa.String(length=16), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("embedding_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "change_type IN ('UPSERT', 'DELETE')",
            name="ck_embedding_sync_changes_type",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            name="fk_embedding_sync_changes_institute_id_institutes",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_embedding_sync_changes"),
    )
    op.create_index(
        "ix_embedding_sync_created_at",
        "embedding_sync_changes",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_embedding_sync_cursor",
        "embedding_sync_changes",
        ["institute_id", "model_version", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop SaaS foundation tables in reverse dependency order."""
    op.drop_index("ix_embedding_sync_cursor", table_name="embedding_sync_changes")
    op.drop_index("ix_embedding_sync_created_at", table_name="embedding_sync_changes")
    op.drop_table("embedding_sync_changes")

    op.drop_index("ix_audit_logs_institute_id", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_action", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_index("ix_devices_institute_id", table_name="devices")
    op.drop_table("devices")

    op.drop_index(
        "ix_institute_memberships_user_id", table_name="institute_memberships"
    )
    op.drop_index(
        "ix_institute_memberships_institute_id", table_name="institute_memberships"
    )
    op.drop_table("institute_memberships")

    op.drop_index("ix_institutes_status", table_name="institutes")
    op.drop_index("ix_institutes_slug", table_name="institutes")
    op.drop_table("institutes")

    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
