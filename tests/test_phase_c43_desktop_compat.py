import inspect
import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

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
from app.database.base import Base
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student
from app.services import attendance_service


class PhaseC43DesktopCompatibilityTestCase(unittest.TestCase):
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

        self.inst1 = Institute(
            id=1,
            name="Inst One",
            slug="inst-one",
            email="i1@example.invalid",
            timezone="Asia/Kolkata",
            status="APPROVED",
        )
        self.inst2 = Institute(
            id=2,
            name="Inst Two",
            slug="inst-two",
            email="i2@example.invalid",
            timezone="America/New_York",
            status="APPROVED",
        )
        self.inst3_suspended = Institute(
            id=3,
            name="Inst Three",
            slug="inst-three",
            email="i3@example.invalid",
            timezone="Asia/Kolkata",
            status="SUSPENDED",
        )
        self.db.add_all([self.inst1, self.inst2, self.inst3_suspended])
        self.db.flush()

        self.db.add_all(
            [
                Classroom(id=1, institute_id=1, name="C1"),
                Classroom(id=2, institute_id=2, name="C2"),
                Classroom(id=3, institute_id=3, name="C3"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="S1", class_id=1),
                Section(id=2, institute_id=2, name="S2", class_id=2),
                Section(id=3, institute_id=3, name="S3", class_id=3),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Student(
                    id=1, institute_id=1, roll_number="101", name="Active Inst1",
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=2, institute_id=1, roll_number="102", name="Inactive Inst1",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=3, institute_id=2, roll_number="201", name="Active Inst2",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
                Student(
                    id=4, institute_id=3, roll_number="301", name="Suspended Inst",
                    class_id=3, section_id=3, status="ACTIVE",
                ),
            ]
        )
        self.db.flush()

        vec1 = [0.0] * 128
        vec2 = [1.0] * 128
        vec_inactive = [0.5] * 128
        self.db.add_all(
            [
                FaceEmbedding(
                    id=1, institute_id=1, student_id=1,
                    embedding=json.dumps(vec1), model_version="dlib-128d", is_active=True,
                ),
                FaceEmbedding(
                    id=2, institute_id=1, student_id=2,
                    embedding=json.dumps(vec_inactive), model_version="dlib-128d", is_active=False,
                ),
                FaceEmbedding(
                    id=3, institute_id=2, student_id=3,
                    embedding=json.dumps(vec2), model_version="dlib-128d", is_active=True,
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_01_02_03_recognition_engine_and_one_arg_signatures(self):
        self.assertIs(recognition_engine.mark_attendance, attendance_service.mark_attendance)

        sig_mark = inspect.signature(attendance_service.mark_attendance)
        params_mark = list(sig_mark.parameters.values())
        self.assertEqual(params_mark[0].name, "student_id")
        self.assertIsNot(params_mark[1].default, inspect.Parameter.empty)
        self.assertIsNot(params_mark[2].default, inspect.Parameter.empty)

        sig_check = inspect.signature(attendance_service.is_attendance_marked)
        params_check = list(sig_check.parameters.values())
        self.assertEqual(params_check[0].name, "student_id")
        self.assertIsNot(params_check[1].default, inspect.Parameter.empty)

        with patch.object(attendance_service, "SessionLocal", self.SessionLocal):
            self.assertFalse(attendance_service.is_attendance_marked(1))
            res = recognition_engine.mark_attendance(1)
            self.assertTrue(res["success"])
            self.assertTrue(attendance_service.is_attendance_marked(1))

    def test_04_05_06_institute_id_timezone_and_duplicate_prevention(self):
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(attendance_service, "SessionLocal", self.SessionLocal), patch.object(
            attendance_service, "datetime", _FixedDateTime
        ):
            r1 = attendance_service.mark_attendance(1)
            r2 = attendance_service.mark_attendance(3)
            dup = attendance_service.mark_attendance(1)

        self.assertTrue(r1["success"])
        self.assertTrue(r2["success"])
        self.assertFalse(dup["success"])
        self.assertEqual(dup["message"], "Attendance already marked today")

        att1 = self.db.query(Attendance).filter(Attendance.id == r1["attendance_id"]).first()
        att2 = self.db.query(Attendance).filter(Attendance.id == r2["attendance_id"]).first()
        self.assertEqual(att1.institute_id, 1)
        self.assertEqual(att1.attendance_date, date(2026, 12, 11))
        self.assertIsNone(att1.device_id)
        self.assertIsNone(att1.marked_by_user_id)
        self.assertEqual(att2.institute_id, 2)
        self.assertEqual(att2.attendance_date, date(2026, 12, 10))

    def test_07_08_09_local_recognition_inactive_and_institute_isolation(self):
        with patch.object(recognition_engine, "SessionLocal", self.SessionLocal):
            loaded = recognition_engine.load_embeddings(institute_id=1)

        # Inactive embedding (id=2) and Inst 2 embedding (id=3) are excluded
        self.assertEqual(sorted(e.student_id for e in loaded), [1])

        # Local recognition still selects closest synthetic 128-d embedding
        live = np.array([0.05] * 128, dtype=np.float64)
        best_student, dist = recognition_engine.recognize_student(
            live, loaded, institute_id=1
        )
        self.assertEqual(best_student, 1)
        self.assertLess(dist, 1.0)

        # Inactive student and suspended institute cannot generate attendance
        with patch.object(attendance_service, "SessionLocal", self.SessionLocal):
            res_inactive = attendance_service.mark_attendance(2)
            res_suspended = attendance_service.mark_attendance(4)
            # When institute_id is explicitly scoped, cross-institute student is rejected
            res_cross = attendance_service.mark_attendance(3, institute_id=1)

        self.assertFalse(res_inactive["success"])
        self.assertFalse(res_suspended["success"])
        self.assertFalse(res_cross["success"])


if __name__ == "__main__":
    unittest.main()
