import asyncio
import csv
from datetime import date, datetime, timezone
import io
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
from app.services.attendance_service import stream_attendance_csv


def _get_export(query_string: str = "", *, token: str = None):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        response_done = asyncio.Event()

        async def receive():
            await response_done.wait()
            return {"type": "http.disconnect"}

        response_status = 500
        response_headers = {}
        chunks = []

        async def send(message):
            nonlocal response_status, response_headers
            if message["type"] == "http.response.start":
                response_status = message["status"]
                response_headers = {
                    k.decode("latin1").lower(): v.decode("latin1")
                    for k, v in message.get("headers", [])
                }
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    response_done.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/attendance/export",
            "raw_path": b"/api/v1/attendance/export",
            "query_string": query_string.encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 50020),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        return response_status, response_headers, b"".join(chunks).decode("utf-8")

    return asyncio.run(_call())


class TestAttendanceExportBackend(unittest.TestCase):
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
            self.admin_b = User(name="Admin B", email="admin@beta.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.teacher_a = User(name="Teacher A", email="teacher@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.super_admin = User(name="Super", email="super@platform.edu", password_hash=hash_password("Pass123!"), is_active=True, is_platform_super_admin=True)
            db.add_all([self.admin_a, self.admin_b, self.teacher_a, self.super_admin])
            db.flush()

            db.add_all([
                InstituteMembership(user_id=self.admin_a.id, institute_id=self.inst_a.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.admin_b.id, institute_id=self.inst_b.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.teacher_a.id, institute_id=self.inst_a.id, role="TEACHER", is_active=True),
            ])

            self.cls_a1 = Classroom(institute_id=self.inst_a.id, name="Class 10, Science")
            self.cls_a2 = Classroom(institute_id=self.inst_a.id, name="Class 9")
            self.cls_b1 = Classroom(institute_id=self.inst_b.id, name="Grade 10")
            db.add_all([self.cls_a1, self.cls_a2, self.cls_b1])
            db.flush()

            self.sec_a1 = Section(institute_id=self.inst_a.id, class_id=self.cls_a1.id, name="A")
            self.sec_a2 = Section(institute_id=self.inst_a.id, class_id=self.cls_a2.id, name="B")
            self.sec_b1 = Section(institute_id=self.inst_b.id, class_id=self.cls_b1.id, name="X")
            db.add_all([self.sec_a1, self.sec_a2, self.sec_b1])
            db.flush()

            self.stu_a1 = Student(institute_id=self.inst_a.id, roll_number="A-01", name='Sharma, "Aarav"', class_id=self.cls_a1.id, section_id=self.sec_a1.id)
            self.stu_a2 = Student(institute_id=self.inst_a.id, roll_number="A-02", name="Diya Patel", class_id=self.cls_a2.id, section_id=self.sec_a2.id)
            self.stu_b1 = Student(institute_id=self.inst_b.id, roll_number="B-01", name="Beta Student", class_id=self.cls_b1.id, section_id=self.sec_b1.id)
            db.add_all([self.stu_a1, self.stu_a2, self.stu_b1])
            db.flush()

            db.add_all([
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a1.id, attendance_date=date(2026, 12, 10), check_in_time=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a1.id, attendance_date=date(2026, 12, 15), check_in_time=datetime(2026, 12, 15, 8, 31, tzinfo=timezone.utc), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a2.id, attendance_date=date(2026, 12, 15), check_in_time=datetime(2026, 12, 15, 8, 35, tzinfo=timezone.utc), status=False),
                Attendance(institute_id=self.inst_b.id, student_id=self.stu_b1.id, attendance_date=date(2026, 12, 15), check_in_time=datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc), status=True),
            ])
            db.commit()

            self.inst_a_id = self.inst_a.id
            self.cls_a1_id = self.cls_a1.id
            self.sec_a1_id = self.sec_a1.id
            self.stu_a1_id = self.stu_a1.id

            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id)
            self.token_teacher_a = create_access_token(str(self.teacher_a.id), self.teacher_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_platform = create_access_token(str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM)
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_date_range_class_section_filtering_and_csv_escaping(self):
        s, headers, body = _get_export(
            f"date_from=2026-12-12&date_to=2026-12-17&class_id={self.cls_a1_id}&section_id={self.sec_a1_id}",
            token=self.token_a,
        )
        self.assertEqual(s, 200)
        self.assertIn("text/csv", headers.get("content-type", ""))
        self.assertIn("attendance_report.csv", headers.get("content-disposition", ""))
        self.assertEqual(headers.get("cache-control"), "private, no-store, max-age=0")

        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(
            rows[0],
            ["Attendance Date", "Student Name", "Roll Number", "Class", "Section", "Check-in Time", "Attendance Status"],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], "2026-12-15")
        self.assertEqual(rows[1][1], 'Sharma, "Aarav"')
        self.assertEqual(rows[1][3], "Class 10, Science")
        self.assertEqual(rows[1][6], "Present")

    def test_invalid_date_range_and_empty_export(self):
        s_bad, _, _ = _get_export("date_from=2026-12-17&date_to=2026-12-10", token=self.token_a)
        self.assertEqual(s_bad, 400)

        s_empty, _, body_empty = _get_export("date_from=2026-01-01&date_to=2026-01-02", token=self.token_a)
        self.assertEqual(s_empty, 200)
        rows = list(csv.reader(io.StringIO(body_empty)))
        self.assertEqual(len(rows), 1)  # Header only

    def test_cross_institute_and_role_authorization(self):
        # Unfiltered export for Institute B sees ONLY Beta Student
        s_b, _, body_b = _get_export("", token=self.token_b)
        self.assertEqual(s_b, 200)
        rows_b = list(csv.reader(io.StringIO(body_b)))
        self.assertEqual(len(rows_b), 2)
        self.assertEqual(rows_b[1][2], "B-01")

        # Cross-institute class_id / student_id rejected with 404
        s_cross_cls, _, _ = _get_export(f"class_id={self.cls_a1_id}", token=self.token_b)
        self.assertEqual(s_cross_cls, 404)
        s_cross_stu, _, _ = _get_export(f"student_id={self.stu_a1_id}", token=self.token_b)
        self.assertEqual(s_cross_stu, 404)

        # Teacher & Platform Super Admin -> 403; unauthenticated -> 401
        for tok in (self.token_teacher_a, self.token_platform):
            s_forb, _, _ = _get_export("", token=tok)
            self.assertEqual(s_forb, 403)
        s_unauth, _, _ = _get_export("")
        self.assertEqual(s_unauth, 401)

    def test_streaming_batching_and_max_rows_limit(self):
        db = self.SessionLocal()
        try:
            chunks = list(
                stream_attendance_csv(
                    db, self.inst_a_id, max_rows=2, batch_size=1
                )
            )
            # 1 header chunk + 2 single-row chunks = 3 chunks
            self.assertEqual(len(chunks), 3)
            all_rows = list(csv.reader(io.StringIO("".join(chunks))))
            self.assertEqual(len(all_rows), 3)  # header + 2 capped rows (out of 3 in inst_a)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
