"""migrate_existing_data_to_first_institute

Revision ID: 80dc20fad67c
Revises: f06406243608
Create Date: 2026-12-09 11:13:34.096672

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '80dc20fad67c'
down_revision: Union[str, Sequence[str], None] = 'f06406243608'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _advance_sequence(conn, table_name: str) -> None:
    conn.execute(
        sa.text(
            f"SELECT setval(pg_get_serial_sequence('{table_name}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {table_name}), 1), "
            f"(SELECT COUNT(*) > 0 FROM {table_name}))"
        )
    )


def upgrade() -> None:
    """Add intermediate tenant/sync columns, convert timestamps, seed Institute 1, and migrate admin."""
    # 1. Add nullable institute_id and new columns to existing tables
    for tbl in ("classes", "sections", "students"):
        op.add_column(tbl, sa.Column("institute_id", sa.Integer(), nullable=True))
        op.create_index(f"ix_{tbl}_institute_id", tbl, ["institute_id"], unique=False)
        op.create_foreign_key(
            f"fk_{tbl}_institute_id_institutes",
            tbl,
            "institutes",
            ["institute_id"],
            ["id"],
        )

    op.add_column("face_embeddings", sa.Column("institute_id", sa.Integer(), nullable=True))
    op.add_column("face_embeddings", sa.Column("model_version", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_face_embeddings_institute_id", "face_embeddings", ["institute_id"], unique=False
    )
    op.create_foreign_key(
        "fk_face_embeddings_institute_id_institutes",
        "face_embeddings",
        "institutes",
        ["institute_id"],
        ["id"],
    )

    op.add_column("attendance", sa.Column("institute_id", sa.Integer(), nullable=True))
    op.add_column("attendance", sa.Column("device_id", sa.Integer(), nullable=True))
    op.add_column("attendance", sa.Column("marked_by_user_id", sa.Integer(), nullable=True))
    op.add_column("attendance", sa.Column("confidence_score", sa.Float(), nullable=True))
    op.add_column("attendance", sa.Column("client_event_id", sa.String(length=64), nullable=True))
    op.add_column(
        "attendance",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_attendance_institute_id", "attendance", ["institute_id"], unique=False)
    op.create_foreign_key(
        "fk_attendance_institute_id_institutes",
        "attendance",
        "institutes",
        ["institute_id"],
        ["id"],
    )

    # 2. Convert naive timestamps using their verified source timezone conventions
    op.execute(
        sa.text(
            "ALTER TABLE face_embeddings "
            "ALTER COLUMN created_at TYPE TIMESTAMPTZ USING created_at AT TIME ZONE 'UTC', "
            "ALTER COLUMN updated_at TYPE TIMESTAMPTZ USING updated_at AT TIME ZONE 'UTC'"
        )
    )
    op.execute(
        sa.text(
            "ALTER TABLE attendance "
            "ALTER COLUMN check_in_time TYPE TIMESTAMPTZ USING check_in_time AT TIME ZONE 'Asia/Kolkata'"
        )
    )

    # 3. Migrate admins -> users, seed Institute 1, create INSTITUTE_ADMIN membership, backfill
    if context.is_offline_mode():
        op.execute(
            sa.text(
                "INSERT INTO users (id, name, email, password_hash, is_platform_super_admin, is_active, token_version) "
                "SELECT id, name, email, password_hash, false, true, 1 FROM admins"
            )
        )
        op.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence('users', 'id'), "
                "COALESCE((SELECT MAX(id) FROM users), 1), (SELECT COUNT(*) > 0 FROM users))"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO institutes (id, name, slug, email, phone, timezone, status, approved_by, approved_at) "
                "VALUES (1, 'Lovely Professional University', 'lovely-professional-university', "
                "'eca@gmail.com', NULL, 'Asia/Kolkata', 'APPROVED', NULL, now())"
            )
        )
        op.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence('institutes', 'id'), "
                "COALESCE((SELECT MAX(id) FROM institutes), 1), (SELECT COUNT(*) > 0 FROM institutes))"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO institute_memberships (user_id, institute_id, role, is_active) "
                "SELECT id, 1, 'INSTITUTE_ADMIN', true FROM admins"
            )
        )
    else:
        conn = op.get_bind()
        admins = conn.execute(
            sa.text("SELECT id, name, email, password_hash FROM admins ORDER BY id")
        ).fetchall()
        if not admins:
            raise RuntimeError("Migration 2 aborted: legacy admins table has no rows.")

        for admin_id, admin_name, admin_email, admin_hash in admins:
            by_email = conn.execute(
                sa.text("SELECT id FROM users WHERE email = :email"),
                {"email": admin_email},
            ).fetchone()
            if by_email is not None and by_email[0] != admin_id:
                raise RuntimeError(
                    f"Migration 2 conflict: user with email {admin_email!r} already exists with different id={by_email[0]} (expected {admin_id})."
                )

            by_id = conn.execute(
                sa.text(
                    "SELECT id, name, email, password_hash FROM users WHERE id = :id"
                ),
                {"id": admin_id},
            ).fetchone()
            if by_id is not None:
                if by_id[1] != admin_name or by_id[2] != admin_email or by_id[3] != admin_hash:
                    raise RuntimeError(
                        f"Migration 2 conflict: existing user id={admin_id} does not match legacy admin record."
                    )
            else:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (id, name, email, password_hash, is_platform_super_admin, is_active, token_version) "
                        "VALUES (:id, :name, :email, :password_hash, false, true, 1)"
                    ),
                    {
                        "id": admin_id,
                        "name": admin_name,
                        "email": admin_email,
                        "password_hash": admin_hash,
                    },
                )
        _advance_sequence(conn, "users")

        inst_by_slug = conn.execute(
            sa.text("SELECT id FROM institutes WHERE slug = 'lovely-professional-university'")
        ).fetchone()
        if inst_by_slug is not None and inst_by_slug[0] != 1:
            raise RuntimeError(
                f"Migration 2 conflict: institute slug 'lovely-professional-university' already exists with id={inst_by_slug[0]}."
            )

        inst_by_id = conn.execute(
            sa.text("SELECT id, name, slug, email, status FROM institutes WHERE id = 1")
        ).fetchone()
        if inst_by_id is not None:
            if (
                inst_by_id[1] != "Lovely Professional University"
                or inst_by_id[2] != "lovely-professional-university"
                or inst_by_id[3] != "eca@gmail.com"
                or inst_by_id[4] != "APPROVED"
            ):
                raise RuntimeError(
                    "Migration 2 conflict: existing institute id=1 has conflicting attributes."
                )
        else:
            conn.execute(
                sa.text(
                    "INSERT INTO institutes (id, name, slug, email, phone, timezone, status, approved_by, approved_at) "
                    "VALUES (1, 'Lovely Professional University', 'lovely-professional-university', "
                    "'eca@gmail.com', NULL, 'Asia/Kolkata', 'APPROVED', NULL, now())"
                )
            )
        _advance_sequence(conn, "institutes")

        for admin_id, _, _, _ in admins:
            existing_mem = conn.execute(
                sa.text(
                    "SELECT id, role, is_active FROM institute_memberships "
                    "WHERE institute_id = 1 AND user_id = :uid"
                ),
                {"uid": admin_id},
            ).fetchone()
            if existing_mem is not None:
                if existing_mem[1] != "INSTITUTE_ADMIN" or existing_mem[2] is not True:
                    raise RuntimeError(
                        f"Migration 2 conflict: membership for user_id={admin_id} at institute_id=1 has unexpected role/status."
                    )
            else:
                conn.execute(
                    sa.text(
                        "INSERT INTO institute_memberships (user_id, institute_id, role, is_active) "
                        "VALUES (:uid, 1, 'INSTITUTE_ADMIN', true)"
                    ),
                    {"uid": admin_id},
                )

    # 4. Backfill existing records to institute_id = 1
    op.execute(sa.text("UPDATE classes SET institute_id = 1 WHERE institute_id IS NULL"))
    op.execute(sa.text("UPDATE sections SET institute_id = 1 WHERE institute_id IS NULL"))
    op.execute(sa.text("UPDATE students SET institute_id = 1 WHERE institute_id IS NULL"))
    op.execute(
        sa.text(
            "UPDATE face_embeddings "
            "SET institute_id = 1, model_version = COALESCE(model_version, 'dlib-128d') "
            "WHERE institute_id IS NULL OR model_version IS NULL"
        )
    )
    op.execute(sa.text("UPDATE attendance SET institute_id = 1 WHERE institute_id IS NULL"))

    # 5. Online post-backfill row-count validation
    if not context.is_offline_mode():
        conn = op.get_bind()
        expected_counts = {
            "classes": 3,
            "sections": 3,
            "students": 4,
            "face_embeddings": 4,
            "attendance": 7,
        }
        for tbl, expected in expected_counts.items():
            total = conn.execute(sa.text(f"SELECT COUNT(*) FROM {tbl}")).scalar()
            nulls = conn.execute(
                sa.text(f"SELECT COUNT(*) FROM {tbl} WHERE institute_id IS NULL")
            ).scalar()
            if total != expected or nulls != 0:
                raise RuntimeError(
                    f"Migration 2 validation failed on {tbl}: total={total} (expected {expected}), null_institute_id={nulls}."
                )
        null_mv = conn.execute(
            sa.text("SELECT COUNT(*) FROM face_embeddings WHERE model_version IS NULL")
        ).scalar()
        if null_mv != 0:
            raise RuntimeError(
                f"Migration 2 validation failed: {null_mv} face_embeddings rows still have NULL model_version."
            )


def downgrade() -> None:
    """Revert Migration 2 schema/data only if no post-migration multi-tenant records exist."""
    if not context.is_offline_mode():
        conn = op.get_bind()
        extra_institutes = conn.execute(
            sa.text("SELECT COUNT(*) FROM institutes WHERE id <> 1")
        ).scalar()
        extra_users = conn.execute(
            sa.text("SELECT COUNT(*) FROM users WHERE id NOT IN (SELECT id FROM admins)")
        ).scalar()
        extra_memberships = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM institute_memberships "
                "WHERE institute_id <> 1 OR user_id NOT IN (SELECT id FROM admins)"
            )
        ).scalar()
        ops_records = (
            conn.execute(sa.text("SELECT COUNT(*) FROM devices")).scalar()
            + conn.execute(sa.text("SELECT COUNT(*) FROM audit_logs")).scalar()
            + conn.execute(sa.text("SELECT COUNT(*) FROM embedding_sync_changes")).scalar()
        )
        if extra_institutes or extra_users or extra_memberships or ops_records:
            raise RuntimeError(
                "Downgrade aborted: post-migration multi-tenant records exist "
                f"(institutes={extra_institutes}, users={extra_users}, "
                f"memberships={extra_memberships}, operational={ops_records})."
            )

        att_sync_refs = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM attendance "
                "WHERE device_id IS NOT NULL "
                "OR marked_by_user_id IS NOT NULL "
                "OR client_event_id IS NOT NULL"
            )
        ).scalar()
        if att_sync_refs:
            raise RuntimeError(
                "Downgrade aborted: attendance rows contain post-migration "
                f"device_id, marked_by_user_id, or client_event_id references (count={att_sync_refs})."
            )

        inst1_approved_by = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM institutes "
                "WHERE id = 1 AND approved_by IS NOT NULL"
            )
        ).scalar()
        if inst1_approved_by:
            raise RuntimeError(
                "Downgrade aborted: institute id=1 has a non-null approved_by reference."
            )

    # Revert timestamp types using explicit source timezone interpretations
    op.execute(
        sa.text(
            "ALTER TABLE attendance "
            "ALTER COLUMN check_in_time TYPE TIMESTAMP WITHOUT TIME ZONE "
            "USING check_in_time AT TIME ZONE 'Asia/Kolkata'"
        )
    )
    op.execute(
        sa.text(
            "ALTER TABLE face_embeddings "
            "ALTER COLUMN created_at TYPE TIMESTAMP WITHOUT TIME ZONE USING created_at AT TIME ZONE 'UTC', "
            "ALTER COLUMN updated_at TYPE TIMESTAMP WITHOUT TIME ZONE USING updated_at AT TIME ZONE 'UTC'"
        )
    )

    # Drop new columns, indexes, and foreign keys
    op.drop_constraint("fk_attendance_institute_id_institutes", "attendance", type_="foreignkey")
    op.drop_index("ix_attendance_institute_id", table_name="attendance")
    op.drop_column("attendance", "created_at")
    op.drop_column("attendance", "client_event_id")
    op.drop_column("attendance", "confidence_score")
    op.drop_column("attendance", "marked_by_user_id")
    op.drop_column("attendance", "device_id")
    op.drop_column("attendance", "institute_id")

    op.drop_constraint(
        "fk_face_embeddings_institute_id_institutes", "face_embeddings", type_="foreignkey"
    )
    op.drop_index("ix_face_embeddings_institute_id", table_name="face_embeddings")
    op.drop_column("face_embeddings", "model_version")
    op.drop_column("face_embeddings", "institute_id")

    for tbl in ("students", "sections", "classes"):
        op.drop_constraint(f"fk_{tbl}_institute_id_institutes", tbl, type_="foreignkey")
        op.drop_index(f"ix_{tbl}_institute_id", table_name=tbl)
        op.drop_column(tbl, "institute_id")

    # Remove only the seeded records
    op.execute(
        sa.text(
            "DELETE FROM institute_memberships "
            "WHERE institute_id = 1 AND user_id IN (SELECT id FROM admins)"
        )
    )
    op.execute(sa.text("DELETE FROM institutes WHERE id = 1"))
    op.execute(sa.text("DELETE FROM users WHERE id IN (SELECT id FROM admins)"))
