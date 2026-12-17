import asyncio
import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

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


import app.main  # noqa: F401
from app.api.auth import reset_login_rate_limiter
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
from app.services import attendance_service


def _http_request(
    method: str,
    path: str,
    *,
    query_string: str = "",
    token: str = None,
    json_body: dict = None,
):
    headers = []
    body = b""
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.append((b"content-type", b"application/json"))

    async def _call():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query_string.encode("utf-8"),
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        sent_body = False
        status_code = None
        resp_body = bytearray()

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                resp_body.extend(message.get("body", b""))

        await app.main.app(scope, receive, send)
        raw_text = resp_body.decode("utf-8")
        try:
            parsed = json.loads(raw_text) if raw_text else None
        except json.JSONDecodeError:
            parsed = raw_text
        return status_code, parsed

    return asyncio.run(_call())


class PhaseD3AttendanceAPITestCase(unittest.TestCase):
    def setUp(self):
        reset_login_rate_limiter()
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

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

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
                    id=1, name="Super", email="super@example.invalid",
                    password_hash=pw, is_platform_super_admin=True, is_active=True, token_version=1,
                ),
                User(
                    id=2, name="Admin 1", email="admin1@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=3, name="Teacher 1", email="teacher1@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=4, name="Operator 1", email="operator1@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=5, name="Viewer 1", email="viewer1@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=6, name="Admin 2", email="admin2@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=2, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(institute_id=1, user_id=3, role="TEACHER", is_active=True),
                InstituteMembership(institute_id=1, user_id=4, role="ATTENDANCE_OPERATOR", is_active=True),
                InstituteMembership(institute_id=1, user_id=5, role="VIEWER", is_active=True),
                InstituteMembership(institute_id=2, user_id=6, role="INSTITUTE_ADMIN", is_active=True),
                Classroom(id=1, institute_id=1, name="C1"),
                Classroom(id=2, institute_id=2, name="C2"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="S1", class_id=1),
                Section(id=2, institute_id=2, name="S2", class_id=2),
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
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=3, institute_id=1, roll_number="103", name="Inactive",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=4, institute_id=2, roll_number="201", name="Charlie",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
            ]
        )
        self.db.commit()

        self.super_token = self._login("super@example.invalid")
        self.admin1_token = self._login("admin1@example.invalid")
        self.teacher1_token = self._login("teacher1@example.invalid")
        self.operator1_token = self._login("operator1@example.invalid")
        self.viewer1_token = self._login("viewer1@example.invalid")
        self.admin2_token = self._login("admin2@example.invalid")

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def _login(self, email: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": "TestPass123!"},
        )
        self.assertEqual(st, 200, f"Login failed: {body}")
        return body["access_token"]

    def test_01_auth_and_role_restrictions(self):
        # Unauthenticated rejected
        for method, path in (
            ("POST", "/api/v1/attendance/mark"),
            ("GET", "/api/v1/attendance/status/1"),
            ("GET", "/api/v1/attendance"),
            ("GET", "/api/v1/attendance/summary/daily"),
            ("GET", "/api/v1/attendance/students/1"),
            ("GET", "/api/v1/attendance/reports"),
        ):
            st, _ = _http_request(method, path)
            self.assertIn(st, (401, 403))

        # Platform super admin rejected on all tenant attendance endpoints
        st, _ = _http_request(
            "POST", "/api/v1/attendance/mark", token=self.super_token, json_body={"student_id": 1}
        )
        self.assertEqual(st, 403)
        st, _ = _http_request("GET", "/api/v1/attendance", token=self.super_token)
        self.assertEqual(st, 403)

        # VIEWER cannot mark attendance
        st, _ = _http_request(
            "POST", "/api/v1/attendance/mark", token=self.viewer1_token, json_body={"student_id": 1}
        )
        self.assertEqual(st, 403)

        # ATTENDANCE_OPERATOR cannot access reports
        st, _ = _http_request(
            "GET",
            "/api/v1/attendance/reports",
            query_string="date_from=2026-12-01&date_to=2026-12-10",
            token=self.operator1_token,
        )
        self.assertEqual(st, 403)

    def test_02_mark_idempotency_mismatch_status_false_and_cross_institute(self):
        # Reject forbidden client fields
        for field in ("institute_id", "marked_by_user_id", "device_id"):
            st, _ = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.admin1_token,
                json_body={"student_id": 1, field: 99},
            )
            self.assertEqual(st, 422)

        # Reject status=False
        st, _ = _http_request(
            "POST",
            "/api/v1/attendance/mark",
            token=self.admin1_token,
            json_body={"student_id": 1, "status": False},
        )
        self.assertEqual(st, 400)

        # Cross-institute student -> 404
        st, _ = _http_request(
            "POST",
            "/api/v1/attendance/mark",
            token=self.admin1_token,
            json_body={"student_id": 4},
        )
        self.assertEqual(st, 404)

        # Inactive student -> 400
        st, _ = _http_request(
            "POST",
            "/api/v1/attendance/mark",
            token=self.admin1_token,
            json_body={"student_id": 3},
        )
        self.assertEqual(st, 400)

        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(attendance_service, "datetime", _FixedDateTime):
            # Mark by TEACHER -> 201 CREATED
            st, body = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.teacher1_token,
                json_body={"student_id": 1, "client_event_id": "evt-d3-1", "confidence_score": 0.91},
            )
            self.assertEqual(st, 201)
            self.assertTrue(body["success"])
            self.assertEqual(body["outcome"], "CREATED")
            self.assertEqual(body["attendance_date"], "2026-12-11")

            att = self.db.query(Attendance).filter(Attendance.id == body["attendance_id"]).first()
            self.assertEqual(att.marked_by_user_id, 3)  # Teacher user ID
            self.assertIsNone(att.device_id)

            # Duplicate event -> 200 DUPLICATE_EVENT
            st, dup_evt = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.operator1_token,
                json_body={"student_id": 1, "client_event_id": "evt-d3-1"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(dup_evt["outcome"], "DUPLICATE_EVENT")
            self.assertEqual(dup_evt["attendance_id"], body["attendance_id"])

            # Payload mismatch -> 409 EVENT_ID_PAYLOAD_MISMATCH
            st, mismatch = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.operator1_token,
                json_body={"student_id": 2, "client_event_id": "evt-d3-1"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # Daily duplicate without client_event_id -> 200 ALREADY_MARKED_TODAY
            st, daily_dup = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.admin1_token,
                json_body={"student_id": 1},
            )
            self.assertEqual(st, 200)
            self.assertFalse(daily_dup["success"])
            self.assertEqual(daily_dup["outcome"], "ALREADY_MARKED_TODAY")

            # Status lookup
            st, status_body = _http_request(
                "GET", "/api/v1/attendance/status/1", token=self.viewer1_token
            )
            self.assertEqual(st, 200)
            self.assertTrue(status_body["marked"])

            st, _ = _http_request(
                "GET", "/api/v1/attendance/status/4", token=self.viewer1_token
            )
            self.assertEqual(st, 404)

    def test_03_list_summary_history_and_reports(self):
        self.db.add_all(
            [
                Attendance(institute_id=1, student_id=1, attendance_date=date(2026, 12, 10), status=True),
                Attendance(institute_id=1, student_id=1, attendance_date=date(2026, 12, 11), status=True),
                Attendance(institute_id=1, student_id=2, attendance_date=date(2026, 12, 11), status=True),
                Attendance(institute_id=2, student_id=4, attendance_date=date(2026, 12, 11), status=True),
            ]
        )
        self.db.commit()

        # List with pagination and filters
        st, listed = _http_request(
            "GET",
            "/api/v1/attendance",
            query_string="attendance_date=2026-12-11&page=1&limit=1",
            token=self.viewer1_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(listed["total"], 2)
        self.assertEqual(len(listed["items"]), 1)

        # Invalid date range -> 400
        st, _ = _http_request(
            "GET",
            "/api/v1/attendance",
            query_string="date_from=2026-12-12&date_to=2026-12-10",
            token=self.viewer1_token,
        )
        self.assertEqual(st, 400)

        # Foreign class_id -> 404
        st, _ = _http_request(
            "GET",
            "/api/v1/attendance",
            query_string="class_id=2",
            token=self.viewer1_token,
        )
        self.assertEqual(st, 404)

        # Daily summary
        st, summary = _http_request(
            "GET",
            "/api/v1/attendance/summary/daily",
            query_string="target_date=2026-12-10",
            token=self.operator1_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(summary["total_active_students"], 2)
        self.assertEqual(summary["present_count"], 1)
        self.assertEqual(summary["absent_count"], 1)
        self.assertEqual(summary["attendance_rate"], 50.0)

        # Student history (own vs foreign)
        st, hist = _http_request(
            "GET",
            "/api/v1/attendance/students/1",
            query_string="date_from=2026-12-10&date_to=2026-12-11",
            token=self.teacher1_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(hist["total"], 2)

        st, _ = _http_request(
            "GET", "/api/v1/attendance/students/4", token=self.teacher1_token
        )
        self.assertEqual(st, 404)

        # Reports (allowed for VIEWER, TEACHER, INSTITUTE_ADMIN)
        st, rep = _http_request(
            "GET",
            "/api/v1/attendance/reports",
            query_string="date_from=2026-12-10&date_to=2026-12-11",
            token=self.viewer1_token,
        )
        self.assertEqual(st, 200)
        by_id = {r["student_id"]: r for r in rep["items"]}
        self.assertNotIn(4, by_id)
        self.assertEqual(by_id[1]["days_present"], 2)
        self.assertEqual(by_id[1]["attendance_rate"], 100.0)

        # OpenAPI schema contains all 6 attendance endpoints
        openapi_paths = set(app.main.app.openapi()["paths"].keys())
        for expected_path in (
            "/api/v1/attendance/mark",
            "/api/v1/attendance/status/{student_id}",
            "/api/v1/attendance",
            "/api/v1/attendance/summary/daily",
            "/api/v1/attendance/students/{student_id}",
            "/api/v1/attendance/reports",
        ):
            self.assertIn(expected_path, openapi_paths)


if __name__ == "__main__":
    unittest.main()
