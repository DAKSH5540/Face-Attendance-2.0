"""baseline_existing_schema

Revision ID: 2f9346e3a6fe
Revises: 
Create Date: 2026-12-09 10:49:55.158662

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2f9346e3a6fe'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create initial baseline schema matching existing PostgreSQL tables."""
    op.create_table(
        "admins",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("password_hash", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="admins_pkey"),
    )
    op.create_index("ix_admins_email", "admins", ["email"], unique=True)

    op.create_table(
        "classes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="classes_pkey"),
        sa.UniqueConstraint("name", name="classes_name_key"),
    )

    op.create_table(
        "sections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("class_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["class_id"], ["classes.id"], name="sections_class_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="sections_pkey"),
    )

    op.create_table(
        "students",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("roll_number", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("class_id", sa.Integer(), nullable=True),
        sa.Column("section_id", sa.Integer(), nullable=True),
        sa.Column("parent_name", sa.String(), nullable=True),
        sa.Column("parent_phone", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["class_id"], ["classes.id"], name="students_class_id_fkey"),
        sa.ForeignKeyConstraint(["section_id"], ["sections.id"], name="students_section_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="students_pkey"),
    )

    op.create_table(
        "face_embeddings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("embedding", sa.Text(), nullable=False),
        sa.Column("image_count", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["student_id"], ["students.id"], name="face_embeddings_student_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="face_embeddings_pkey"),
    )

    op.create_table(
        "attendance",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("attendance_date", sa.Date(), nullable=False),
        sa.Column("check_in_time", sa.DateTime(), server_default=sa.text("now()"), nullable=True),
        sa.Column("status", sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(["student_id"], ["students.id"], name="attendance_student_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="attendance_pkey"),
    )


def downgrade() -> None:
    """Drop initial baseline tables in reverse dependency order."""
    op.drop_table("attendance")
    op.drop_table("face_embeddings")
    op.drop_table("students")
    op.drop_table("sections")
    op.drop_table("classes")
    op.drop_index("ix_admins_email", table_name="admins")
    op.drop_table("admins")
