import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.models.attendance import Attendance
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student
from app.services import attendance_service
from app.services.attendance_service import (
    ATTENDANCE_LOCK_NAMESPACE,
    _acquire_student_attendance_lock,
    is_attendance_marked,
    mark_attendance,
)


class PhaseC25AttendanceServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Institute.__table__.create(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE classes ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "institute_id INTEGER REFERENCES institutes(id), "
                    "name VARCHAR NOT NULL)"
                )
            )
        Section.__table__.create(self.engine)
        Student.__table__.create(self.engine)
        Attendance.__table__.create(self.engine)

        self.SessionTesting = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        self.db = self.SessionTesting()

        self.inst1 = Institute(
            id=1,
            name="Institute One",
            slug="institute-one",
            email="one@inst.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
        )
        self.inst2 = Institute(
            id=2,
            name="Institute Two",
            slug="institute-two",
            email="two@inst.com",
            status="APPROVED",
            timezone="America/New_York",
        )
        self.inst3 = Institute(
            id=3,
            name="Suspended Institute",
            slug="suspended-institute",
            email="susp@inst.com",
            status="SUSPENDED",
            timezone="Asia/Kolkata",
        )
        self.db.add_all([self.inst1, self.inst2, self.inst3])
        self.db.flush()

        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO classes (id, institute_id, name) VALUES "
                    "(1, 1, 'C1'), (2, 2, 'C2'), (3, 3, 'C3')"
                )
            )
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="A", class_id=1),
                Section(id=2, institute_id=2, name="A", class_id=2),
                Section(id=3, institute_id=3, name="A", class_id=3),
            ]
        )
        self.db.flush()

        self.st1_active = Student(
            id=1,
            institute_id=1,
            roll_number="101",
            name="Active Inst1",
            class_id=1,
            section_id=1,
            status="ACTIVE",
        )
        self.st1_inactive = Student(
            id=2,
            institute_id=1,
            roll_number="102",
            name="Inactive Inst1",
            class_id=1,
            section_id=1,
            status="INACTIVE",
        )
        self.st2_active = Student(
            id=3,
            institute_id=2,
            roll_number="201",
            name="Active Inst2",
            class_id=2,
            section_id=2,
            status="ACTIVE",
        )
        self.st3_suspended_inst = Student(
            id=4,
            institute_id=3,
            roll_number="301",
            name="Suspended Inst Student",
            class_id=3,
            section_id=3,
            status="ACTIVE",
        )
        self.db.add_all(
            [
                self.st1_active,
                self.st1_inactive,
                self.st2_active,
                self.st3_suspended_inst,
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_01_valid_active_student_and_duplicate_prevention(self):
        res = mark_attendance(1, db=self.db)
        self.assertTrue(res["success"])
        self.assertEqual(res["message"], "Attendance marked successfully")
        att = (
            self.db.query(Attendance)
            .filter(Attendance.id == res["attendance_id"])
            .first()
        )
        self.assertIsNotNone(att)
        self.assertEqual(att.institute_id, 1)
        self.assertEqual(att.student_id, 1)
        self.assertTrue(is_attendance_marked(1, db=self.db))

        # Second call same day -> rejected
        dup = mark_attendance(1, db=self.db)
        self.assertFalse(dup["success"])
        self.assertEqual(dup["message"], "Attendance already marked today")

    def test_02_03_04_missing_inactive_orphan_and_suspended_institute_rejected(self):
        missing = mark_attendance(9999, db=self.db)
        self.assertFalse(missing["success"])
        self.assertEqual(missing["message"], "Student not found")

        inactive = mark_attendance(2, db=self.db)
        self.assertFalse(inactive["success"])
        self.assertEqual(inactive["message"], "Student is not active")

        # Post-Migration 3: Student.institute_id is NOT NULL at DB level
        with patch.object(self.db, "query") as mock_query:
            orphan = Student(
                id=5,
                institute_id=None,
                roll_number="501",
                name="Orphan Student",
                class_id=1,
                section_id=1,
                status="ACTIVE",
            )
            mock_query.return_value.filter.return_value.first.return_value = orphan
            no_inst = mark_attendance(5, db=self.db)
            self.assertFalse(no_inst["success"])

        susp = mark_attendance(4, db=self.db)
        self.assertFalse(susp["success"])
        self.assertEqual(susp["message"], "Institute is not approved")

    def test_05_institute_local_timezone_date_calculation(self):
        # 2026-12-10 20:00:00 UTC == 2026-12-11 01:30:00 Asia/Kolkata == 2026-12-10 15:00:00 America/New_York
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(attendance_service, "datetime", _FixedDateTime):
            r1 = mark_attendance(1, db=self.db)
            r2 = mark_attendance(3, db=self.db)

        att1 = self.db.query(Attendance).filter(Attendance.id == r1["attendance_id"]).first()
        att2 = self.db.query(Attendance).filter(Attendance.id == r2["attendance_id"]).first()
        self.assertEqual(att1.attendance_date, date(2026, 12, 11))
        self.assertEqual(att1.institute_id, 1)
        self.assertEqual(att2.attendance_date, date(2026, 12, 10))
        self.assertEqual(att2.institute_id, 2)

    def test_06_cross_institute_isolation_when_institute_id_scoped(self):
        # Passing institute_id=2 for Institute 1's student (id=1) is rejected
        res = mark_attendance(1, db=self.db, institute_id=2)
        self.assertFalse(res["success"])
        self.assertEqual(res["message"], "Student not found")
        self.assertFalse(is_attendance_marked(1, db=self.db, institute_id=2))

    def test_07_one_argument_recognition_engine_compatibility(self):
        with patch.object(attendance_service, "SessionLocal", self.SessionTesting):
            res = mark_attendance(1)
            self.assertTrue(res["success"])
            self.assertTrue(is_attendance_marked(1))
            res_dup = mark_attendance(1)
            self.assertFalse(res_dup["success"])

    def test_08_pg_advisory_lock_invoked_on_postgresql(self):
        mock_db = MagicMock()
        mock_db.get_bind.return_value.dialect.name = "postgresql"
        _acquire_student_attendance_lock(mock_db, 7)
        mock_db.execute.assert_called_once()
        args, _ = mock_db.execute.call_args
        self.assertIn("pg_advisory_xact_lock", str(args[0]))
        self.assertEqual(
            args[1], {"ns": ATTENDANCE_LOCK_NAMESPACE, "student_id": 7}
        )


if __name__ == "__main__":
    unittest.main()
