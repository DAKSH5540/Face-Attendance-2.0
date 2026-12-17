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
from app.core.auth import TOKEN_SCOPE_TENANT, create_access_token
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
            "client": ("127.0.0.1", 50021),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestStudentAttendanceHistory(unittest.TestCase):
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
            db.add_all([self.admin_a, self.admin_b])
            db.flush()

            db.add_all([
                InstituteMembership(user_id=self.admin_a.id, institute_id=self.inst_a.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.admin_b.id, institute_id=self.inst_b.id, role="INSTITUTE_ADMIN", is_active=True),
            ])

            cls_a = Classroom(institute_id=self.inst_a.id, name="Class 10")
            db.add(cls_a)
            db.flush()
            sec_a = Section(institute_id=self.inst_a.id, class_id=cls_a.id, name="A")
            db.add(sec_a)
            db.flush()

            self.stu_a = Student(institute_id=self.inst_a.id, roll_number="A-01", name="Aarav", class_id=cls_a.id, section_id=sec_a.id)
            db.add(self.stu_a)
            db.flush()

            # 3 recorded days across a 10-day calendar span: 2 present, 1 absent
            db.add_all([
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a.id, attendance_date=date(2026, 12, 1), check_in_time=datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc), status=True),
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a.id, attendance_date=date(2026, 12, 5), check_in_time=datetime(2026, 12, 5, 8, 30, tzinfo=timezone.utc), status=False),
                Attendance(institute_id=self.inst_a.id, student_id=self.stu_a.id, attendance_date=date(2026, 12, 10), check_in_time=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc), status=True),
            ])
            db.commit()

            self.stu_a_id = self.stu_a.id
            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id)
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_summary_metrics_and_pagination_consistency(self):
        # Page 1 and Page 2 with limit=1 must report the exact same summary over all 3 recorded days
        s1, d1 = _get_json(
            f"/api/v1/attendance/students/{self.stu_a_id}",
            query_string="date_from=2026-12-01&date_to=2026-12-10&page=1&limit=1",
            token=self.token_a,
        )
        self.assertEqual(s1, 200)
        self.assertEqual(len(d1["items"]), 1)
        self.assertEqual(d1["total"], 3)
        self.assertEqual(d1["days_present"], 2)
        self.assertEqual(d1["days_recorded"], 3)
        self.assertEqual(d1["attendance_rate"], 66.67)

        s2, d2 = _get_json(
            f"/api/v1/attendance/students/{self.stu_a_id}",
            query_string="date_from=2026-12-01&date_to=2026-12-10&page=2&limit=1",
            token=self.token_a,
        )
        self.assertEqual(s2, 200)
        self.assertEqual(len(d2["items"]), 1)
        self.assertEqual(d2["days_present"], 2)
        self.assertEqual(d2["days_recorded"], 3)
        self.assertEqual(d2["attendance_rate"], 66.67)

    def test_date_range_filtering_and_backward_compatible_list(self):
        s_range, d_range = _get_json(
            f"/api/v1/attendance/students/{self.stu_a_id}",
            query_string="date_from=2026-12-05&date_to=2026-12-10",
            token=self.token_a,
        )
        self.assertEqual(s_range, 200)
        self.assertEqual(d_range["days_recorded"], 2)
        self.assertEqual(d_range["days_present"], 1)
        self.assertEqual(d_range["attendance_rate"], 50.0)

        s_bad, _ = _get_json(
            f"/api/v1/attendance/students/{self.stu_a_id}",
            query_string="date_from=2026-12-10&date_to=2026-12-01",
            token=self.token_a,
        )
        self.assertEqual(s_bad, 400)

        # Existing /attendance list remains unchanged (items, total, page, limit)
        s_list, d_list = _get_json("/api/v1/attendance", token=self.token_a)
        self.assertEqual(s_list, 200)
        self.assertEqual(set(d_list.keys()), {"items", "total", "page", "limit"})

    def test_tenant_isolation_and_unauthenticated_rejected(self):
        s_cross, _ = _get_json(f"/api/v1/attendance/students/{self.stu_a_id}", token=self.token_b)
        self.assertEqual(s_cross, 404)

        s_unauth, _ = _get_json(f"/api/v1/attendance/students/{self.stu_a_id}")
        self.assertEqual(s_unauth, 401)


if __name__ == "__main__":
    unittest.main()
