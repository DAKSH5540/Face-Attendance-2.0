import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pydantic import ValidationError
from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.models  # noqa: F401
from app.ai import recognition_engine
from app.core.security import hash_password
from app.database.base import Base
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.schemas.attendance import (
    AttendanceFilterParams,
    AttendanceMarkRequest,
)
from app.services import attendance_service


class PhaseD2AttendanceServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        pw = hash_password("TestPass123!")
        self.db.add_all(
            [
                Institute(
                    id=1, name="Inst One", slug="inst-one", email="i1@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                Institute(
                    id=2, name="Inst Two", slug="inst-two", email="i2@example.invalid",
                    timezone="America/New_York", status="APPROVED",
                ),
                User(
                    id=1, name="Admin 1", email="a1@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=2, name="Admin 2", email="a2@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(institute_id=2, user_id=2, role="INSTITUTE_ADMIN", is_active=True),
                Classroom(id=1, institute_id=1, name="C1"),
                Classroom(id=2, institute_id=1, name="C1B"),
                Classroom(id=3, institute_id=2, name="C2"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="S1", class_id=1),
                Section(id=2, institute_id=1, name="S1B", class_id=2),
                Section(id=3, institute_id=2, name="S2", class_id=3),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Student(
                    id=1, institute_id=1, roll_number="101", name="Alice",
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=2, institute_id=1, roll_number="102", name="Bob",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
                Student(
                    id=3, institute_id=1, roll_number="103", name="Inactive Student",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=4, institute_id=2, roll_number="201", name="Charlie",
                    class_id=3, section_id=3, status="ACTIVE",
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_01_schema_validation_rejects_forbidden_and_invalid_fields(self):
        for forbidden in ("institute_id", "marked_by_user_id", "device_id", "embedding"):
            with self.assertRaises(ValidationError):
                AttendanceMarkRequest(student_id=1, **{forbidden: 99})

        with self.assertRaises(ValidationError):
            AttendanceMarkRequest(student_id=1, confidence_score=1.5)

        with self.assertRaises(ValidationError):
            AttendanceMarkRequest(student_id=1, confidence_score=-0.1)

        with self.assertRaises(ValidationError):
            AttendanceMarkRequest(student_id=1, client_event_id="   ")

        with self.assertRaises(ValidationError):
            AttendanceFilterParams(date_from=date(2026, 12, 10), date_to=date(2026, 12, 1))

        with self.assertRaises(ValidationError):
            AttendanceFilterParams(limit=500)

        valid = AttendanceMarkRequest(
            student_id=1, client_event_id=" evt-1 ", confidence_score=0.92
        )
        self.assertEqual(valid.client_event_id, "evt-1")
        self.assertTrue(valid.status)

    def test_02_tenant_mark_idempotency_mismatch_and_cross_institute_event_ids(self):
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(attendance_service, "datetime", _FixedDateTime):
            res = attendance_service.mark_attendance_for_tenant(
                self.db,
                1,
                1,
                marked_by_user_id=1,
                client_event_id="evt-shared-001",
                confidence_score=0.95,
            )
            self.assertTrue(res["success"])
            self.assertEqual(res["outcome"], "CREATED")
            self.assertEqual(res["attendance_date"], date(2026, 12, 11))

            att = self.db.query(Attendance).filter(Attendance.id == res["attendance_id"]).first()
            self.assertEqual(att.institute_id, 1)
            self.assertEqual(att.marked_by_user_id, 1)
            self.assertIsNone(att.device_id)

            # Same institute + same client_event_id + same payload -> DUPLICATE_EVENT
            dup = attendance_service.mark_attendance_for_tenant(
                self.db,
                1,
                1,
                marked_by_user_id=1,
                client_event_id="evt-shared-001",
            )
            self.assertTrue(dup["success"])
            self.assertEqual(dup["outcome"], "DUPLICATE_EVENT")
            self.assertEqual(dup["attendance_id"], res["attendance_id"])

            # Same institute + same client_event_id + different student -> EVENT_ID_PAYLOAD_MISMATCH
            mismatch = attendance_service.mark_attendance_for_tenant(
                self.db,
                1,
                2,
                marked_by_user_id=1,
                client_event_id="evt-shared-001",
            )
            self.assertFalse(mismatch["success"])
            self.assertEqual(mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # Same institute + same student + no client_event_id -> ALREADY_MARKED_TODAY
            daily_dup = attendance_service.mark_attendance_for_tenant(
                self.db, 1, 1, marked_by_user_id=1
            )
            self.assertFalse(daily_dup["success"])
            self.assertEqual(daily_dup["outcome"], "ALREADY_MARKED_TODAY")

            # Different institute may reuse the same client_event_id and uses its own timezone
            inst2_res = attendance_service.mark_attendance_for_tenant(
                self.db,
                2,
                4,
                marked_by_user_id=2,
                client_event_id="evt-shared-001",
            )
            self.assertTrue(inst2_res["success"])
            self.assertEqual(inst2_res["outcome"], "CREATED")
            self.assertEqual(inst2_res["attendance_date"], date(2026, 12, 10))

    def test_03_cross_institute_and_inactive_rejections(self):
        with self.assertRaises(attendance_service.ResourceNotFoundError):
            attendance_service.mark_attendance_for_tenant(self.db, 1, 4, marked_by_user_id=1)

        with self.assertRaises(attendance_service.StudentInactiveError):
            attendance_service.mark_attendance_for_tenant(self.db, 1, 3, marked_by_user_id=1)

        with self.assertRaises(attendance_service.ResourceNotFoundError):
            attendance_service.get_attendance_status_for_today(self.db, 1, 4)

        with self.assertRaises(attendance_service.ResourceNotFoundError):
            attendance_service.list_attendance(self.db, 1, class_id=3)

        with self.assertRaises(attendance_service.ResourceNotFoundError):
            attendance_service.list_attendance(self.db, 1, class_id=1, section_id=2)

    def test_04_list_history_summary_and_report_calculations(self):
        self.db.add_all(
            [
                Attendance(institute_id=1, student_id=1, attendance_date=date(2026, 12, 10), status=True),
                Attendance(institute_id=1, student_id=1, attendance_date=date(2026, 12, 11), status=True),
                Attendance(institute_id=1, student_id=2, attendance_date=date(2026, 12, 11), status=True),
                Attendance(institute_id=2, student_id=4, attendance_date=date(2026, 12, 11), status=True),
            ]
        )
        self.db.commit()

        # List with class filter and pagination
        listed = attendance_service.list_attendance(
            self.db, 1, attendance_date=date(2026, 12, 11), page=1, limit=1
        )
        self.assertEqual(listed["total"], 2)
        self.assertEqual(len(listed["items"]), 1)

        listed_class2 = attendance_service.list_attendance(self.db, 1, class_id=2)
        self.assertEqual(listed_class2["total"], 1)
        self.assertEqual(listed_class2["items"][0]["student_id"], 2)

        # History for student 1
        hist = attendance_service.get_student_attendance_history(
            self.db, 1, 1, date_from=date(2026, 12, 10), date_to=date(2026, 12, 11)
        )
        self.assertEqual(hist["total"], 2)

        # Daily summary for Inst 1 on 2026-12-10 (2 active students: 1 present, 1 absent -> 50.0%)
        summary = attendance_service.get_daily_attendance_summary(
            self.db, 1, target_date=date(2026, 12, 10)
        )
        self.assertEqual(summary["total_active_students"], 2)
        self.assertEqual(summary["present_count"], 1)
        self.assertEqual(summary["absent_count"], 1)
        self.assertEqual(summary["attendance_rate"], 50.0)

        # Report over 2 days (2026-12-10 to 2026-12-11) for Inst 1
        report = attendance_service.get_attendance_report(
            self.db, 1, date_from=date(2026, 12, 10), date_to=date(2026, 12, 11)
        )
        rows_by_id = {r["student_id"]: r for r in report["items"]}
        self.assertNotIn(4, rows_by_id)
        self.assertEqual(rows_by_id[1]["days_present"], 2)
        self.assertEqual(rows_by_id[1]["attendance_rate"], 100.0)
        self.assertEqual(rows_by_id[2]["days_present"], 1)
        self.assertEqual(rows_by_id[2]["attendance_rate"], 50.0)

    def test_05_recognition_engine_one_arg_compatibility(self):
        with patch.object(attendance_service, "SessionLocal", self.SessionLocal):
            self.assertFalse(attendance_service.is_attendance_marked(1))
            res = recognition_engine.mark_attendance(1)
            self.assertTrue(res["success"])
            self.assertTrue(attendance_service.is_attendance_marked(1))


if __name__ == "__main__":
    unittest.main()
