import json
import sys
import unittest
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


class PhaseC44RecognitionIsolationTestCase(unittest.TestCase):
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

        self.db.add_all(
            [
                Institute(
                    id=1, name="Inst A", slug="inst-a", email="a@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                Institute(
                    id=2, name="Inst B", slug="inst-b", email="b@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                Institute(
                    id=3, name="Inst Suspended", slug="inst-susp", email="s@example.invalid",
                    timezone="Asia/Kolkata", status="SUSPENDED",
                ),
                Institute(
                    id=4, name="Inst Pending", slug="inst-pend", email="p@example.invalid",
                    timezone="Asia/Kolkata", status="PENDING",
                ),
            ]
        )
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
                    id=1, institute_id=1, roll_number="A1", name="Active A",
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=2, institute_id=1, roll_number="A2", name="Inactive A",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=3, institute_id=2, roll_number="B1", name="Active B",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
                Student(
                    id=4, institute_id=3, roll_number="S1", name="Suspended Inst Student",
                    class_id=3, section_id=3, status="ACTIVE",
                ),
            ]
        )
        self.db.flush()

        self.vec_a = [0.0] * 128
        self.vec_b = [1.0] * 128
        self.vec_inactive_student = [0.25] * 128

        self.db.add_all(
            [
                FaceEmbedding(
                    id=1, institute_id=1, student_id=1,
                    embedding=json.dumps(self.vec_a), model_version="dlib-128d", is_active=True,
                ),
                # Active embedding belonging to INACTIVE student -> must be excluded
                FaceEmbedding(
                    id=2, institute_id=1, student_id=2,
                    embedding=json.dumps(self.vec_inactive_student), model_version="dlib-128d", is_active=True,
                ),
                FaceEmbedding(
                    id=3, institute_id=2, student_id=3,
                    embedding=json.dumps(self.vec_b), model_version="dlib-128d", is_active=True,
                ),
                FaceEmbedding(
                    id=4, institute_id=3, student_id=4,
                    embedding=json.dumps([0.75] * 128), model_version="dlib-128d", is_active=True,
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_01_02_06_load_embeddings_scoped_and_excludes_inactive_students(self):
        emb_a = recognition_engine.load_embeddings(1, db=self.db)
        emb_b = recognition_engine.load_embeddings(2, db=self.db)

        self.assertEqual([e.student_id for e in emb_a], [1])
        self.assertEqual([e.student_id for e in emb_b], [3])

    def test_03_cross_institute_embedding_cannot_match_or_pass_validation(self):
        # Live vector identical to Institute B's student 3 cannot match during Institute A session
        live_b = np.array(self.vec_b, dtype=np.float64)
        res = recognition_engine.recognize_and_mark_attendance(1, live_b, db=self.db)
        self.assertFalse(res["recognized"])
        self.assertEqual(res["message"], "Unknown Person")
        self.assertEqual(self.db.query(Attendance).count(), 0)

        # Passing foreign embedding directly into recognize_student raises ValueError
        foreign_emb = self.db.query(FaceEmbedding).filter(FaceEmbedding.id == 3).first()
        with self.assertRaises(ValueError):
            recognition_engine.recognize_student(live_b, [foreign_emb], institute_id=1)

    def test_04_05_missing_invalid_and_unapproved_institute_rejected(self):
        live_a = np.array(self.vec_a, dtype=np.float64)
        emb_a = recognition_engine.load_embeddings(1, db=self.db)

        # Missing institute_id on recognize_student raises TypeError
        with self.assertRaises(TypeError):
            recognition_engine.recognize_student(live_a, emb_a)

        for bad_id in (None, 0, -5, True):
            with self.assertRaises(ValueError):
                recognition_engine.load_embeddings(bad_id, db=self.db)
            with self.assertRaises(ValueError):
                recognition_engine.recognize_student(live_a, emb_a, bad_id)

        # Suspended (3) and Pending (4) and Non-existent (999)
        for inst_id in (3, 4, 999):
            with self.assertRaises(ValueError):
                recognition_engine.load_embeddings(inst_id, db=self.db)

    def test_07_08_09_attendance_marked_with_session_institute_threshold_and_dedup(self):
        # Exact match for student 1 in Institute A (distance 0.0 < 0.50)
        live_a = np.array(self.vec_a, dtype=np.float64)
        res1 = recognition_engine.recognize_and_mark_attendance(1, live_a, db=self.db)
        self.assertTrue(res1["recognized"])
        self.assertTrue(res1["success"])
        self.assertEqual(res1["student_id"], 1)
        self.assertLess(res1["distance"], recognition_engine.THRESHOLD)

        att = self.db.query(Attendance).filter(Attendance.id == res1["attendance_id"]).first()
        self.assertIsNotNone(att)
        self.assertEqual(att.institute_id, 1)
        self.assertEqual(att.student_id, 1)

        # Duplicate prevention still works on second recognition
        dup = recognition_engine.recognize_and_mark_attendance(1, live_a, db=self.db)
        self.assertTrue(dup["recognized"])
        self.assertFalse(dup["success"])
        self.assertEqual(dup["message"], "Attendance already marked today")

        # Distance >= 0.50 is rejected as Unknown Person
        # 128 dims each +0.05 -> Euclidean distance = sqrt(128 * 0.0025) = sqrt(0.32) ~= 0.5657 >= 0.50
        far_vec = np.array([0.05] * 128, dtype=np.float64)
        res_far = recognition_engine.recognize_and_mark_attendance(1, far_vec, db=self.db)
        self.assertFalse(res_far["recognized"])
        self.assertGreaterEqual(res_far["distance"], recognition_engine.THRESHOLD)
        self.assertEqual(res_far["message"], "Unknown Person")


if __name__ == "__main__":
    unittest.main()
