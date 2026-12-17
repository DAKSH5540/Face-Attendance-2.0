"""enforce_multi_tenant_constraints

Revision ID: 914ed3f16921
Revises: ed1dd71a923d
Create Date: 2026-12-10 21:24:57.302996

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '914ed3f16921'
down_revision: Union[str, Sequence[str], None] = 'ed1dd71a923d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _run_preflight_checks(bind) -> None:
    """Verify existing rows satisfy all NOT NULL, uniqueness, and composite FK constraints."""
    checks = [
        (
            "classes.institute_id contains NULL",
            "SELECT COUNT(*) FROM classes WHERE institute_id IS NULL",
        ),
        (
            "sections.institute_id or sections.class_id contains NULL",
            "SELECT COUNT(*) FROM sections WHERE institute_id IS NULL OR class_id IS NULL",
        ),
        (
            "students.institute_id, class_id, or section_id contains NULL",
            "SELECT COUNT(*) FROM students WHERE institute_id IS NULL OR class_id IS NULL OR section_id IS NULL",
        ),
        (
            "face_embeddings.institute_id or model_version contains NULL",
            "SELECT COUNT(*) FROM face_embeddings WHERE institute_id IS NULL OR model_version IS NULL",
        ),
        (
            "attendance.institute_id contains NULL",
            "SELECT COUNT(*) FROM attendance WHERE institute_id IS NULL",
        ),
        (
            "duplicate (institute_id, name) in classes",
            "SELECT COUNT(*) FROM (SELECT institute_id, name FROM classes GROUP BY institute_id, name HAVING COUNT(*) > 1) t",
        ),
        (
            "duplicate (institute_id, class_id, name) in sections",
            "SELECT COUNT(*) FROM (SELECT institute_id, class_id, name FROM sections GROUP BY institute_id, class_id, name HAVING COUNT(*) > 1) t",
        ),
        (
            "duplicate (institute_id, roll_number) in students",
            "SELECT COUNT(*) FROM (SELECT institute_id, roll_number FROM students GROUP BY institute_id, roll_number HAVING COUNT(*) > 1) t",
        ),
        (
            "duplicate active face_embeddings per (institute_id, student_id)",
            "SELECT COUNT(*) FROM (SELECT institute_id, student_id FROM face_embeddings WHERE is_active = true GROUP BY institute_id, student_id HAVING COUNT(*) > 1) t",
        ),
        (
            "duplicate (institute_id, student_id, attendance_date) in attendance",
            "SELECT COUNT(*) FROM (SELECT institute_id, student_id, attendance_date FROM attendance GROUP BY institute_id, student_id, attendance_date HAVING COUNT(*) > 1) t",
        ),
        (
            "duplicate (institute_id, client_event_id) in attendance",
            "SELECT COUNT(*) FROM (SELECT institute_id, client_event_id FROM attendance WHERE client_event_id IS NOT NULL GROUP BY institute_id, client_event_id HAVING COUNT(*) > 1) t",
        ),
        (
            "cross-institute sections -> classes reference",
            "SELECT COUNT(*) FROM sections s LEFT JOIN classes c ON c.institute_id = s.institute_id AND c.id = s.class_id WHERE c.id IS NULL",
        ),
        (
            "cross-institute students -> classes reference",
            "SELECT COUNT(*) FROM students st LEFT JOIN classes c ON c.institute_id = st.institute_id AND c.id = st.class_id WHERE c.id IS NULL",
        ),
        (
            "cross-institute students -> sections reference",
            "SELECT COUNT(*) FROM students st LEFT JOIN sections sec ON sec.institute_id = st.institute_id AND sec.class_id = st.class_id AND sec.id = st.section_id WHERE sec.id IS NULL",
        ),
        (
            "cross-institute face_embeddings -> students reference",
            "SELECT COUNT(*) FROM face_embeddings fe LEFT JOIN students st ON st.institute_id = fe.institute_id AND st.id = fe.student_id WHERE st.id IS NULL",
        ),
        (
            "cross-institute attendance -> students reference",
            "SELECT COUNT(*) FROM attendance a LEFT JOIN students st ON st.institute_id = a.institute_id AND st.id = a.student_id WHERE st.id IS NULL",
        ),
        (
            "cross-institute attendance -> devices reference",
            "SELECT COUNT(*) FROM attendance a LEFT JOIN devices d ON d.institute_id = a.institute_id AND d.id = a.device_id WHERE a.device_id IS NOT NULL AND d.id IS NULL",
        ),
        (
            "cross-institute attendance -> institute_memberships reference",
            "SELECT COUNT(*) FROM attendance a LEFT JOIN institute_memberships m ON m.institute_id = a.institute_id AND m.user_id = a.marked_by_user_id WHERE a.marked_by_user_id IS NOT NULL AND m.user_id IS NULL",
        ),
    ]
    for description, sql in checks:
        violations = bind.execute(sa.text(sql)).scalar_one()
        if violations:
            raise RuntimeError(
                f"Migration 3 preflight check failed ({description}): {violations} violating row(s)"
            )


def upgrade() -> None:
    """Enforce multi-tenant NOT NULL, uniqueness, and composite foreign-key constraints."""
    if not context.is_offline_mode():
        _run_preflight_checks(op.get_bind())

    # 1. Classes
    op.alter_column("classes", "institute_id", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("classes_name_key", "classes", type_="unique")
    op.create_unique_constraint("uq_classes_institute_name", "classes", ["institute_id", "name"])
    op.create_unique_constraint("uq_classes_institute_id_id", "classes", ["institute_id", "id"])

    # 2. Sections
    op.alter_column("sections", "institute_id", existing_type=sa.Integer(), nullable=False)
    op.alter_column("sections", "class_id", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("sections_class_id_fkey", "sections", type_="foreignkey")
    op.create_unique_constraint(
        "uq_sections_institute_class_name",
        "sections",
        ["institute_id", "class_id", "name"],
    )
    op.create_unique_constraint("uq_sections_institute_id_id", "sections", ["institute_id", "id"])
    op.create_unique_constraint(
        "uq_sections_institute_class_id",
        "sections",
        ["institute_id", "class_id", "id"],
    )
    op.create_foreign_key(
        "fk_sections_institute_class",
        "sections",
        "classes",
        ["institute_id", "class_id"],
        ["institute_id", "id"],
    )

    # 3. Students
    op.alter_column("students", "institute_id", existing_type=sa.Integer(), nullable=False)
    op.alter_column("students", "class_id", existing_type=sa.Integer(), nullable=False)
    op.alter_column("students", "section_id", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("students_class_id_fkey", "students", type_="foreignkey")
    op.drop_constraint("students_section_id_fkey", "students", type_="foreignkey")
    op.create_unique_constraint(
        "uq_students_institute_roll_number",
        "students",
        ["institute_id", "roll_number"],
    )
    op.create_unique_constraint("uq_students_institute_id_id", "students", ["institute_id", "id"])
    op.create_foreign_key(
        "fk_students_institute_class",
        "students",
        "classes",
        ["institute_id", "class_id"],
        ["institute_id", "id"],
    )
    op.create_foreign_key(
        "fk_students_institute_class_section",
        "students",
        "sections",
        ["institute_id", "class_id", "section_id"],
        ["institute_id", "class_id", "id"],
    )

    # 4. Face embeddings
    op.alter_column("face_embeddings", "institute_id", existing_type=sa.Integer(), nullable=False)
    op.alter_column(
        "face_embeddings",
        "model_version",
        existing_type=sa.String(length=64),
        nullable=False,
    )
    op.drop_constraint("face_embeddings_student_id_fkey", "face_embeddings", type_="foreignkey")
    op.create_foreign_key(
        "fk_face_embeddings_institute_student",
        "face_embeddings",
        "students",
        ["institute_id", "student_id"],
        ["institute_id", "id"],
    )
    op.create_index(
        "uq_face_embeddings_active_student",
        "face_embeddings",
        ["institute_id", "student_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index(
        "ix_face_embeddings_active",
        "face_embeddings",
        ["institute_id", "is_active"],
        unique=False,
    )

    # 5. Attendance (keep device_id and marked_by_user_id nullable)
    op.alter_column("attendance", "institute_id", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("attendance_student_id_fkey", "attendance", type_="foreignkey")
    op.create_unique_constraint(
        "uq_attendance_institute_student_date",
        "attendance",
        ["institute_id", "student_id", "attendance_date"],
    )
    op.create_unique_constraint(
        "uq_attendance_institute_client_event",
        "attendance",
        ["institute_id", "client_event_id"],
    )
    op.create_foreign_key(
        "fk_attendance_institute_student",
        "attendance",
        "students",
        ["institute_id", "student_id"],
        ["institute_id", "id"],
    )
    op.create_foreign_key(
        "fk_attendance_institute_device",
        "attendance",
        "devices",
        ["institute_id", "device_id"],
        ["institute_id", "id"],
    )
    op.create_foreign_key(
        "fk_attendance_institute_marked_by",
        "attendance",
        "institute_memberships",
        ["institute_id", "marked_by_user_id"],
        ["institute_id", "user_id"],
    )
    op.create_index(
        "ix_attendance_institute_date",
        "attendance",
        ["institute_id", "attendance_date"],
        unique=False,
    )


def downgrade() -> None:
    """Revert multi-tenant constraints back to Migration 2 / B.1 schema."""
    if not context.is_offline_mode():
        bind = op.get_bind()
        dup_classes = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM (SELECT name FROM classes GROUP BY name HAVING COUNT(*) > 1) t"
            )
        ).scalar_one()
        if dup_classes:
            raise RuntimeError(
                "Cannot downgrade Migration 3: duplicate class names exist across institutes, "
                "which violates legacy classes_name_key."
            )

    # 5. Attendance
    op.drop_index("ix_attendance_institute_date", table_name="attendance")
    op.drop_constraint("fk_attendance_institute_marked_by", "attendance", type_="foreignkey")
    op.drop_constraint("fk_attendance_institute_device", "attendance", type_="foreignkey")
    op.drop_constraint("fk_attendance_institute_student", "attendance", type_="foreignkey")
    op.drop_constraint("uq_attendance_institute_client_event", "attendance", type_="unique")
    op.drop_constraint("uq_attendance_institute_student_date", "attendance", type_="unique")
    op.create_foreign_key(
        "attendance_student_id_fkey",
        "attendance",
        "students",
        ["student_id"],
        ["id"],
    )
    op.alter_column("attendance", "institute_id", existing_type=sa.Integer(), nullable=True)

    # 4. Face embeddings
    op.drop_index("ix_face_embeddings_active", table_name="face_embeddings")
    op.drop_index("uq_face_embeddings_active_student", table_name="face_embeddings")
    op.drop_constraint(
        "fk_face_embeddings_institute_student",
        "face_embeddings",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "face_embeddings_student_id_fkey",
        "face_embeddings",
        "students",
        ["student_id"],
        ["id"],
    )
    op.alter_column(
        "face_embeddings",
        "model_version",
        existing_type=sa.String(length=64),
        nullable=True,
    )
    op.alter_column("face_embeddings", "institute_id", existing_type=sa.Integer(), nullable=True)

    # 3. Students
    op.drop_constraint("fk_students_institute_class_section", "students", type_="foreignkey")
    op.drop_constraint("fk_students_institute_class", "students", type_="foreignkey")
    op.drop_constraint("uq_students_institute_id_id", "students", type_="unique")
    op.drop_constraint("uq_students_institute_roll_number", "students", type_="unique")
    op.create_foreign_key(
        "students_section_id_fkey",
        "students",
        "sections",
        ["section_id"],
        ["id"],
    )
    op.create_foreign_key(
        "students_class_id_fkey",
        "students",
        "classes",
        ["class_id"],
        ["id"],
    )
    op.alter_column("students", "section_id", existing_type=sa.Integer(), nullable=True)
    op.alter_column("students", "class_id", existing_type=sa.Integer(), nullable=True)
    op.alter_column("students", "institute_id", existing_type=sa.Integer(), nullable=True)

    # 2. Sections
    op.drop_constraint("fk_sections_institute_class", "sections", type_="foreignkey")
    op.drop_constraint("uq_sections_institute_class_id", "sections", type_="unique")
    op.drop_constraint("uq_sections_institute_id_id", "sections", type_="unique")
    op.drop_constraint("uq_sections_institute_class_name", "sections", type_="unique")
    op.create_foreign_key(
        "sections_class_id_fkey",
        "sections",
        "classes",
        ["class_id"],
        ["id"],
    )
    op.alter_column("sections", "class_id", existing_type=sa.Integer(), nullable=True)
    op.alter_column("sections", "institute_id", existing_type=sa.Integer(), nullable=True)

    # 1. Classes
    op.drop_constraint("uq_classes_institute_id_id", "classes", type_="unique")
    op.drop_constraint("uq_classes_institute_name", "classes", type_="unique")
    op.create_unique_constraint("classes_name_key", "classes", ["name"])
    op.alter_column("classes", "institute_id", existing_type=sa.Integer(), nullable=True)
