import asyncio
from datetime import date, datetime, timezone
import json
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine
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


import app.main  # noqa: F401
from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_TENANT,
    create_access_token,
)
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User


def _get_json(path: str, *, query_string: str = "", token: str = None):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        async def receive():
            return {"type": "http.disconnect"}

        response_status = 500
        chunks = []

        async def send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string.encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 50022),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestAttendanceAnalytics(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

        db = self.SessionLocal()
        try:
            self.inst_a = Institute(name="Alpha", slug="alpha", email="a@alpha.edu", status="APPROVED")
            self.inst_b = Institute(name="Beta", slug="beta", email="b@beta.edu", status="APPROVED")
            db.add_all([self.inst_a, self.inst_b])
            db.flush()

            self.admin_a = User(name="Admin A", email="admin@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.teacher_a = User(name="Teacher A", email="teacher@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.viewer_a = User(name="Viewer A", email="viewer@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.admin_b = User(name="Admin B", email="admin@beta.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.super_admin = User(name="Super", email="super@platform.edu", password_hash=hash_password("Pass123!"), is_active=True, is_platform_super_admin=True)
            db.add_all([self.admin_a, self.teacher_a, self.viewer_a, self.admin_b, self.super_admin])
            db.flush()

            db.add_all([
                InstituteMembership(user_id=self.admin_a.id, institute_id=self.inst_a.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.teacher_a.id, institute_id=self.inst_a.id, role="TEACHER", is_active=True),
                InstituteMembership(user_id=self.viewer_a.id, institute_id=self.inst_a.id, role="VIEWER", is_active=True),
                InstituteMembership(user_id=self.admin_b.id, institute_id=self.inst_b.id, role="INSTITUTE_ADMIN", is_active=True),
            ])

            # Classes: Class 10 (healthy >=75%), Class 9 (low <75%), Class 8 (zero records)
            self.cls10 = Classroom(institute_id=self.inst_a.id, name="Class 10")
            self.cls9 = Classroom(institute_id=self.inst_a.id, name="Class 9")
            self.cls8 = Classroom(institute_id=self.inst_a.id, name="Class 8")
            self.cls_b = Classroom(institute_id=self.inst_b.id, name="Grade 10")
            db.add_all([self.cls10, self.cls9, self.cls8, self.cls_b])
            db.flush()

            self.sec10_a = Section(institute_id=self.inst_a.id, class_id=self.cls10.id, name="A")
            self.sec10_b = Section(institute_id=self.inst_a.id, class_id=self.cls10.id, name="B")
            self.sec9_a = Section(institute_id=self.inst_a.id, class_id=self.cls9.id, name="A")
            self.sec8_a = Section(institute_id=self.inst_a.id, class_id=self.cls8.id, name="A")
            self.sec_b = Section(institute_id=self.inst_b.id, class_id=self.cls_b.id, name="X")
            db.add_all([self.sec10_a, self.sec10_b, self.sec9_a, self.sec8_a, self.sec_b])
            db.flush()

            # Students: 3 active in Class 10 (2 in A, 1 in B), 1 inactive in Class 10 A, 1 active in Class 9, 1 active in Class 8
            s10_a1 = Student(institute_id=self.inst_a.id, roll_number="10A-1", name="S1", class_id=self.cls10.id, section_id=self.sec10_a.id, status="ACTIVE")
            s10_a2 = Student(institute_id=self.inst_a.id, roll_number="10A-2", name="S2", class_id=self.cls10.id, section_id=self.sec10_a.id, status="ACTIVE")
            s10_b1 = Student(institute_id=self.inst_a.id, roll_number="10B-1", name="S3", class_id=self.cls10.id, section_id=self.sec10_b.id, status="ACTIVE")
            s10_inact = Student(institute_id=self.inst_a.id, roll_number="10A-9", name="S_INACT", class_id=self.cls10.id, section_id=self.sec10_a.id, status="INACTIVE")
            s9_a1 = Student(institute_id=self.inst_a.id, roll_number="9A-1", name="S4", class_id=self.cls9.id, section_id=self.sec9_a.id, status="ACTIVE")
            s8_a1 = Student(institute_id=self.inst_a.id, roll_number="8A-1", name="S5", class_id=self.cls8.id, section_id=self.sec8_a.id, status="ACTIVE")
            s_b1 = Student(institute_id=self.inst_b.id, roll_number="B-1", name="SB", class_id=self.cls_b.id, section_id=self.sec_b.id, status="ACTIVE")
            db.add_all([s10_a1, s10_a2, s10_b1, s10_inact, s9_a1, s8_a1, s_b1])
            db.flush()

            # Attendance over 2026-12-01..2026-12-10 (unrecorded days like Dec 2..9 must NOT count as absences)
            # Class 10: s10_a1 present Dec 1 & Dec 10; s10_a2 present Dec 1; s10_b1 absent Dec 10 -> 3 present, 1 absent (75.0%, 3 distinct students)
            # Class 9: s9_a1 present Dec 1, absent Dec 5, absent Dec 10 -> 1 present, 2 absent (33.33%, low_attendance=True, 1 distinct student)
            # Class 8: 0 records (attendance_rate=0.0, low_attendance=False)
            # Out-of-range record on Nov 25 for s10_a1 should be excluded
            db.add_all([
                Attendance(institute_id=self.inst_a.id, student_id=s10_a1.id, attendance_date=date(2026, 11, 25), status=False),
                Attendance(institute_id=self.inst_a.id, student_id=s10_a1.id, attendance_date=date(2026, 12, 1), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=s10_a1.id, attendance_date=date(2026, 12, 10), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=s10_a2.id, attendance_date=date(2026, 12, 1), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=s10_b1.id, attendance_date=date(2026, 12, 10), status=False),
                Attendance(institute_id=self.inst_a.id, student_id=s9_a1.id, attendance_date=date(2026, 12, 1), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=s9_a1.id, attendance_date=date(2026, 12, 5), status=False),
                Attendance(institute_id=self.inst_a.id, student_id=s9_a1.id, attendance_date=date(2026, 12, 10), status=False),
                Attendance(institute_id=self.inst_b.id, student_id=s_b1.id, attendance_date=date(2026, 12, 1), status=True),
            ])
            db.commit()

            self.cls10_id = self.cls10.id
            self.cls9_id = self.cls9.id
            self.cls8_id = self.cls8.id
            self.sec10_a_id = self.sec10_a.id
            self.sec9_a_id = self.sec9_a.id

            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_teacher = create_access_token(str(self.teacher_a.id), self.teacher_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_viewer = create_access_token(str(self.viewer_a.id), self.viewer_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id)
            self.token_platform = create_access_token(str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM)
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_overall_class_section_and_daily_trend_aggregations(self):
        s, data = _get_json(
            "/api/v1/attendance/analytics",
            query_string="date_from=2026-12-01&date_to=2026-12-10",
            token=self.token_a,
        )
        self.assertEqual(s, 200)
        self.assertEqual(data["low_attendance_threshold"], 75.0)

        # Overall: 5 active enrolled students, 4 distinct students with records, 4 present, 3 absent, 7 total -> 57.14%
        self.assertEqual(data["overall"], {
            "enrolled_students": 5,
            "students_with_records": 4,
            "present_records": 4,
            "absent_records": 3,
            "total_records": 7,
            "attendance_rate": 57.14,
        })

        cls_by_id = {c["class_id"]: c for c in data["classes"]}
        self.assertEqual(cls_by_id[self.cls10_id]["enrolled_students"], 3)
        self.assertEqual(cls_by_id[self.cls10_id]["students_with_records"], 3)
        self.assertEqual(cls_by_id[self.cls10_id]["present_records"], 3)
        self.assertEqual(cls_by_id[self.cls10_id]["absent_records"], 1)
        self.assertEqual(cls_by_id[self.cls10_id]["attendance_rate"], 75.0)
        self.assertFalse(cls_by_id[self.cls10_id]["low_attendance"])

        self.assertEqual(cls_by_id[self.cls9_id]["attendance_rate"], 33.33)
        self.assertTrue(cls_by_id[self.cls9_id]["low_attendance"])

        # Zero-record class: rate 0, low_attendance=False
        self.assertEqual(cls_by_id[self.cls8_id]["total_records"], 0)
        self.assertEqual(cls_by_id[self.cls8_id]["attendance_rate"], 0.0)
        self.assertFalse(cls_by_id[self.cls8_id]["low_attendance"])

        # Section-wise
        sec_by_id = {sec["section_id"]: sec for sec in data["sections"]}
        self.assertEqual(sec_by_id[self.sec10_a_id]["enrolled_students"], 2)
        self.assertEqual(sec_by_id[self.sec10_a_id]["students_with_records"], 2)
        self.assertEqual(sec_by_id[self.sec10_a_id]["present_records"], 3)
        self.assertEqual(sec_by_id[self.sec10_a_id]["absent_records"], 0)
        self.assertEqual(sec_by_id[self.sec10_a_id]["attendance_rate"], 100.0)

        # Daily trends: only the 3 dates with actual records (Dec 1, Dec 5, Dec 10)
        self.assertEqual(
            [d["attendance_date"] for d in data["daily_trends"]],
            ["2026-12-01", "2026-12-05", "2026-12-10"],
        )
        self.assertEqual(data["daily_trends"][0]["attendance_rate"], 100.0)
        self.assertEqual(data["daily_trends"][1]["attendance_rate"], 0.0)
        self.assertEqual(data["daily_trends"][2]["attendance_rate"], 33.33)

    def test_class_section_and_date_filtering_and_validation(self):
        # Filter by section_id only -> scopes to parent class + section
        s_sec, d_sec = _get_json(
            "/api/v1/attendance/analytics",
            query_string=f"date_from=2026-12-01&date_to=2026-12-10&section_id={self.sec10_a_id}",
            token=self.token_a,
        )
        self.assertEqual(s_sec, 200)
        self.assertEqual(d_sec["overall"]["enrolled_students"], 2)
        self.assertEqual(d_sec["overall"]["present_records"], 3)
        self.assertEqual(len(d_sec["classes"]), 1)
        self.assertEqual(len(d_sec["sections"]), 1)

        # Mismatched class_id and section_id -> 404 (ResourceNotFoundError)
        s_mis, _ = _get_json(
            "/api/v1/attendance/analytics",
            query_string=f"date_from=2026-12-01&date_to=2026-12-10&class_id={self.cls10_id}&section_id={self.sec9_a_id}",
            token=self.token_a,
        )
        self.assertEqual(s_mis, 404)

        # Invalid date range -> 400
        s_bad_date, _ = _get_json(
            "/api/v1/attendance/analytics",
            query_string="date_from=2026-12-10&date_to=2026-12-01",
            token=self.token_a,
        )
        self.assertEqual(s_bad_date, 400)

    def test_tenant_isolation_and_role_authorization(self):
        # Teacher and Viewer can access; Platform Super Admin -> 403; Unauthenticated -> 401
        for tok in (self.token_teacher, self.token_viewer):
            s_ok, _ = _get_json(
                "/api/v1/attendance/analytics",
                query_string="date_from=2026-12-01&date_to=2026-12-10",
                token=tok,
            )
            self.assertEqual(s_ok, 200)

        s_plat, _ = _get_json(
            "/api/v1/attendance/analytics",
            query_string="date_from=2026-12-01&date_to=2026-12-10",
            token=self.token_platform,
        )
        self.assertEqual(s_plat, 403)

        s_unauth, _ = _get_json(
            "/api/v1/attendance/analytics",
            query_string="date_from=2026-12-01&date_to=2026-12-10",
        )
        self.assertEqual(s_unauth, 401)

        # Institute B cannot query Institute A's class_id or section_id
        s_cross, _ = _get_json(
            "/api/v1/attendance/analytics",
            query_string=f"date_from=2026-12-01&date_to=2026-12-10&class_id={self.cls10_id}",
            token=self.token_b,
        )
        self.assertEqual(s_cross, 404)

        s_b, d_b = _get_json(
            "/api/v1/attendance/analytics",
            query_string="date_from=2026-12-01&date_to=2026-12-10",
            token=self.token_b,
        )
        self.assertEqual(s_b, 200)
        self.assertEqual(d_b["overall"]["enrolled_students"], 1)
        self.assertEqual(d_b["overall"]["present_records"], 1)


if __name__ == "__main__":
    unittest.main()
