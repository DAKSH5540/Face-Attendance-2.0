"""add_email_verification_and_invitations

Revision ID: ed1dd71a923d
Revises: 80dc20fad67c
Create Date: 2026-12-10 19:43:12.183358

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'ed1dd71a923d'
down_revision: Union[str, Sequence[str], None] = '80dc20fad67c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add email verification columns/tokens and institute invitations."""
    op.add_column(
        "users",
        sa.Column(
            "requires_email_verification",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "users",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "email_verification_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_email_verification_tokens_user_id_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_email_verification_tokens"),
        sa.UniqueConstraint(
            "token_hash", name="uq_email_verification_tokens_token_hash"
        ),
    )
    op.create_index(
        "ix_email_verification_tokens_user_id",
        "email_verification_tokens",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_email_verification_tokens_user_active",
        "email_verification_tokens",
        ["user_id", "used_at", "expires_at"],
        unique=False,
    )

    op.create_table(
        "institute_invitations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("institute_id", sa.Integer(), nullable=False),
        sa.Column("invited_email", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("invited_by", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('INSTITUTE_ADMIN', 'TEACHER', 'ATTENDANCE_OPERATOR', 'VIEWER')",
            name="ck_institute_invitations_role",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'REVOKED', 'EXPIRED')",
            name="ck_institute_invitations_status",
        ),
        sa.ForeignKeyConstraint(
            ["institute_id"],
            ["institutes.id"],
            name="fk_institute_invitations_institute_id_institutes",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by"],
            ["users.id"],
            name="fk_institute_invitations_invited_by_users",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_institute_invitations"),
        sa.UniqueConstraint("token_hash", name="uq_institute_invitations_token_hash"),
    )
    op.create_index(
        "ix_institute_invitations_institute_id",
        "institute_invitations",
        ["institute_id"],
        unique=False,
    )
    op.create_index(
        "uq_institute_invitations_pending_email",
        "institute_invitations",
        ["institute_id", sa.text("lower(invited_email)")],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )


def downgrade() -> None:
    """Drop email verification and invitation tables/columns if no active records exist."""
    if not context.is_offline_mode():
        conn = op.get_bind()
        evt_count = conn.execute(
            sa.text("SELECT COUNT(*) FROM email_verification_tokens")
        ).scalar()
        inv_count = conn.execute(
            sa.text("SELECT COUNT(*) FROM institute_invitations")
        ).scalar()
        ver_users = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM users "
                "WHERE requires_email_verification = true OR email_verified_at IS NOT NULL"
            )
        ).scalar()
        if evt_count or inv_count or ver_users:
            raise RuntimeError(
                "Downgrade aborted: email verification or invitation records exist "
                f"(tokens={evt_count}, invitations={inv_count}, verified_users={ver_users})."
            )

    op.drop_index(
        "uq_institute_invitations_pending_email", table_name="institute_invitations"
    )
    op.drop_index(
        "ix_institute_invitations_institute_id", table_name="institute_invitations"
    )
    op.drop_table("institute_invitations")

    op.drop_index(
        "ix_email_verification_tokens_user_active",
        table_name="email_verification_tokens",
    )
    op.drop_index(
        "ix_email_verification_tokens_user_id",
        table_name="email_verification_tokens",
    )
    op.drop_table("email_verification_tokens")

    op.drop_column("users", "email_verified_at")
    op.drop_column("users", "requires_email_verification")
