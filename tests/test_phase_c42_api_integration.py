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
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.services import dashboard_service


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


class PhaseC42APIIntegrationTestCase(unittest.TestCase):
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

        self.inst1 = Institute(
            id=1,
            name="Alpha Institute",
            slug="alpha-inst",
            email="alpha@example.invalid",
            timezone="Asia/Kolkata",
            status="APPROVED",
        )
        self.inst2 = Institute(
            id=2,
            name="Beta Institute",
            slug="beta-inst",
            email="beta@example.invalid",
            timezone="America/New_York",
            status="APPROVED",
        )
        self.super_admin = User(
            id=1,
            name="Super Admin",
            email="super@example.invalid",
            password_hash=pw,
            is_platform_super_admin=True,
            is_active=True,
            token_version=1,
        )
        self.admin1 = User(
            id=2,
            name="Admin One",
            email="admin1@example.invalid",
            password_hash=pw,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.teacher1 = User(
            id=3,
            name="Teacher One",
            email="teacher1@example.invalid",
            password_hash=pw,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.operator1 = User(
            id=4,
            name="Operator One",
            email="operator1@example.invalid",
            password_hash=pw,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.viewer1 = User(
            id=5,
            name="Viewer One",
            email="viewer1@example.invalid",
            password_hash=pw,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.admin2 = User(
            id=6,
            name="Admin Two",
            email="admin2@example.invalid",
            password_hash=pw,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.db.add_all(
            [
                self.inst1,
                self.inst2,
                self.super_admin,
                self.admin1,
                self.teacher1,
                self.operator1,
                self.viewer1,
                self.admin2,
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
        status, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": "TestPass123!"},
        )
        self.assertEqual(status, 200, f"Login failed for {email}: {body}")
        return body["access_token"]

    def test_01_authentication_and_me(self):
        # Wrong password -> 401
        st, _ = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": "admin1@example.invalid", "password": "WrongPassword!"},
        )
        self.assertEqual(st, 401)

        # Missing auth -> 401/403
        st, _ = _http_request("GET", "/api/v1/me")
        self.assertIn(st, (401, 403))

        # Invalid token -> 401
        st, _ = _http_request("GET", "/api/v1/me", token="invalid.jwt.token")
        self.assertEqual(st, 401)

        # Tenant token -> 200
        st, body = _http_request("GET", "/api/v1/me", token=self.admin1_token)
        self.assertEqual(st, 200)
        self.assertEqual(body["email"], "admin1@example.invalid")
        self.assertEqual(body["institute_id"], 1)

        # Platform super admin token -> 200
        st, body = _http_request("GET", "/api/v1/me", token=self.super_token)
        self.assertEqual(st, 200)
        self.assertTrue(body["is_platform_super_admin"])

    def test_02_classes_sections_and_rbac(self):
        # Unauthenticated rejected
        st, _ = _http_request("GET", "/api/v1/classes")
        self.assertIn(st, (401, 403))

        # Platform super admin cannot hit tenant endpoints
        st, _ = _http_request("GET", "/api/v1/classes", token=self.super_token)
        self.assertEqual(st, 403)

        # Tenant cannot hit platform endpoints
        st, _ = _http_request("GET", "/api/v1/platform/institutes", token=self.admin1_token)
        self.assertEqual(st, 403)

        # Super admin can hit platform endpoints
        st, _ = _http_request("GET", "/api/v1/platform/institutes", token=self.super_token)
        self.assertEqual(st, 200)

        # INSTITUTE_ADMIN creates class in Inst 1
        st, c1 = _http_request(
            "POST", "/api/v1/classes", token=self.admin1_token, json_body={"name": "Grade 10"}
        )
        self.assertEqual(st, 201)
        c1_id = c1["id"]

        # Duplicate class in same institute rejected
        st, _ = _http_request(
            "POST", "/api/v1/classes", token=self.admin1_token, json_body={"name": "Grade 10"}
        )
        self.assertEqual(st, 409)

        # Same class name in Inst 2 allowed
        st, c2 = _http_request(
            "POST", "/api/v1/classes", token=self.admin2_token, json_body={"name": "Grade 10"}
        )
        self.assertEqual(st, 201)
        c2_id = c2["id"]

        # Read-only roles cannot create class/section
        for tok in (self.teacher1_token, self.operator1_token, self.viewer1_token):
            st, _ = _http_request(
                "POST", "/api/v1/classes", token=tok, json_body={"name": "Blocked"}
            )
            self.assertEqual(st, 403)
            st, _ = _http_request(
                "POST",
                "/api/v1/sections",
                token=tok,
                json_body={"name": "X", "class_id": c1_id},
            )
            self.assertEqual(st, 403)

        # List classes is tenant-scoped
        st, list1 = _http_request("GET", "/api/v1/classes", token=self.teacher1_token)
        self.assertEqual(st, 200)
        self.assertEqual([c["id"] for c in list1], [c1_id])

        # Create section in Inst 1
        st, s1 = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin1_token,
            json_body={"name": "A", "class_id": c1_id},
        )
        self.assertEqual(st, 201)

        # Cross-institute class_id rejected on section create
        st, _ = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin1_token,
            json_body={"name": "Cross", "class_id": c2_id},
        )
        self.assertEqual(st, 404)

        # List sections tenant-scoped
        st, sec_list = _http_request("GET", "/api/v1/sections", token=self.viewer1_token)
        self.assertEqual(st, 200)
        self.assertEqual(len(sec_list), 1)
        self.assertEqual(sec_list[0]["id"], s1["id"])

    def test_03_students_crud_search_pagination_and_isolation(self):
        _, c1 = _http_request(
            "POST", "/api/v1/classes", token=self.admin1_token, json_body={"name": "C1"}
        )
        _, s1 = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin1_token,
            json_body={"name": "S1", "class_id": c1["id"]},
        )
        _, c2 = _http_request(
            "POST", "/api/v1/classes", token=self.admin2_token, json_body={"name": "C2"}
        )
        _, s2 = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin2_token,
            json_body={"name": "S2", "class_id": c2["id"]},
        )

        # Create 2 students in Inst 1 and 1 in Inst 2 (same roll_number allowed across institutes)
        st, st1 = _http_request(
            "POST",
            "/api/v1/students",
            token=self.admin1_token,
            json_body={
                "roll_number": "101",
                "name": "Alice Test",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        self.assertEqual(st, 201)
        st, st2 = _http_request(
            "POST",
            "/api/v1/students",
            token=self.admin1_token,
            json_body={
                "roll_number": "102",
                "name": "Bob Test",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        self.assertEqual(st, 201)
        st, st_inst2 = _http_request(
            "POST",
            "/api/v1/students",
            token=self.admin2_token,
            json_body={
                "roll_number": "101",
                "name": "Inst2 Student",
                "class_id": c2["id"],
                "section_id": s2["id"],
            },
        )
        self.assertEqual(st, 201)

        # Search & pagination in Inst 1
        st, searched = _http_request(
            "GET", "/api/v1/students", query_string="search=Alice", token=self.teacher1_token
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(searched), 1)
        self.assertEqual(searched[0]["id"], st1["id"])

        st, paged = _http_request(
            "GET", "/api/v1/students", query_string="page=2&limit=1", token=self.viewer1_token
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(paged), 1)
        self.assertEqual(paged[0]["id"], st2["id"])

        # Get by ID own vs cross-institute
        st, got = _http_request("GET", f"/api/v1/students/{st1['id']}", token=self.operator1_token)
        self.assertEqual(st, 200)
        self.assertEqual(got["roll_number"], "101")

        st, _ = _http_request("GET", f"/api/v1/students/{st_inst2['id']}", token=self.admin1_token)
        self.assertEqual(st, 404)

        # Update own vs cross-institute & RBAC
        st, _ = _http_request(
            "PUT",
            f"/api/v1/students/{st1['id']}",
            token=self.teacher1_token,
            json_body={
                "roll_number": "101",
                "name": "Blocked",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        self.assertEqual(st, 403)

        st, updated = _http_request(
            "PUT",
            f"/api/v1/students/{st1['id']}",
            token=self.admin1_token,
            json_body={
                "roll_number": "101",
                "name": "Alice Updated",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(updated["name"], "Alice Updated")

        st, _ = _http_request(
            "PUT",
            f"/api/v1/students/{st_inst2['id']}",
            token=self.admin1_token,
            json_body={
                "roll_number": "101",
                "name": "Cross Update",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        self.assertEqual(st, 404)

        # Soft delete own vs cross-institute
        st, _ = _http_request("DELETE", f"/api/v1/students/{st_inst2['id']}", token=self.admin1_token)
        self.assertEqual(st, 404)

        st, _ = _http_request("DELETE", f"/api/v1/students/{st2['id']}", token=self.admin1_token)
        self.assertEqual(st, 200)
        st, got2 = _http_request("GET", f"/api/v1/students/{st2['id']}", token=self.admin1_token)
        self.assertEqual(st, 200)
        self.assertEqual(got2["status"], "INACTIVE")

    def test_04_face_registration_and_isolation(self):
        _, c1 = _http_request(
            "POST", "/api/v1/classes", token=self.admin1_token, json_body={"name": "FC1"}
        )
        _, s1 = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin1_token,
            json_body={"name": "FS1", "class_id": c1["id"]},
        )
        _, st1 = _http_request(
            "POST",
            "/api/v1/students",
            token=self.admin1_token,
            json_body={
                "roll_number": "F01",
                "name": "Face Student",
                "class_id": c1["id"],
                "section_id": s1["id"],
            },
        )
        _, c2 = _http_request(
            "POST", "/api/v1/classes", token=self.admin2_token, json_body={"name": "FC2"}
        )
        _, s2 = _http_request(
            "POST",
            "/api/v1/sections",
            token=self.admin2_token,
            json_body={"name": "FS2", "class_id": c2["id"]},
        )
        _, st2 = _http_request(
            "POST",
            "/api/v1/students",
            token=self.admin2_token,
            json_body={
                "roll_number": "F02",
                "name": "Foreign Student",
                "class_id": c2["id"],
                "section_id": s2["id"],
            },
        )

        # Read-only roles cannot register
        for tok in (self.teacher1_token, self.operator1_token, self.viewer1_token):
            st, _ = _http_request(
                "POST",
                "/api/v1/face/register",
                token=tok,
                json_body={"student_id": st1["id"], "embedding": json.dumps([0.1] * 128), "image_count": 5},
            )
            self.assertEqual(st, 403)

        # Register synthetic embedding
        st, reg = _http_request(
            "POST",
            "/api/v1/face/register",
            token=self.admin1_token,
            json_body={"student_id": st1["id"], "embedding": json.dumps([0.1] * 128), "image_count": 5},
        )
        self.assertEqual(st, 200)
        self.assertEqual(reg["message"], "Face registered successfully")

        # Get status (allowed for read roles, rejected cross-institute)
        st, status_body = _http_request(
            "GET", f"/api/v1/face/student/{st1['id']}", token=self.viewer1_token
        )
        self.assertEqual(st, 200)
        self.assertTrue(status_body["registered"])

        st, _ = _http_request(
            "GET", f"/api/v1/face/student/{st2['id']}", token=self.admin1_token
        )
        self.assertEqual(st, 404)

        # Re-register own vs cross-institute
        st, upd = _http_request(
            "PUT",
            f"/api/v1/face/student/{st1['id']}",
            token=self.admin1_token,
            json_body={"student_id": st1["id"], "embedding": json.dumps([0.3] * 128), "image_count": 5},
        )
        self.assertEqual(st, 200)
        self.assertEqual(upd["message"], "Face re-registered successfully")

        st, _ = _http_request(
            "PUT",
            f"/api/v1/face/student/{st2['id']}",
            token=self.admin1_token,
            json_body={"student_id": st2["id"], "embedding": json.dumps([0.3] * 128), "image_count": 5},
        )
        self.assertEqual(st, 404)

    def test_05_dashboard_isolation_and_timezone(self):
        # Seed classes, sections, students, embeddings, attendance for Inst 1 (Asia/Kolkata) & Inst 2 (America/New_York)
        c1 = Classroom(id=10, institute_id=1, name="DC1")
        s1 = Section(id=10, institute_id=1, name="DS1", class_id=10)
        c2 = Classroom(id=20, institute_id=2, name="DC2")
        s2 = Section(id=20, institute_id=2, name="DS2", class_id=20)
        self.db.add_all([c1, s1, c2, s2])
        self.db.flush()
        self.db.add_all(
            [
                Student(id=10, institute_id=1, roll_number="D1", name="S1", class_id=10, section_id=10, status="ACTIVE"),
                Student(id=11, institute_id=1, roll_number="D2", name="S2", class_id=10, section_id=10, status="INACTIVE"),
                Student(id=20, institute_id=2, roll_number="D3", name="S3", class_id=20, section_id=20, status="ACTIVE"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                FaceEmbedding(institute_id=1, student_id=10, embedding="[0.1]", model_version="dlib-128d", is_active=True),
                FaceEmbedding(institute_id=2, student_id=20, embedding="[0.2]", model_version="dlib-128d", is_active=True),
            ]
        )
        self.db.add_all(
            [
                Attendance(institute_id=1, student_id=10, attendance_date=date(2026, 12, 11)),
                Attendance(institute_id=2, student_id=20, attendance_date=date(2026, 12, 10)),
            ]
        )
        self.db.commit()

        # Unauthorized & platform token rejected
        st, _ = _http_request("GET", "/api/v1/dashboard")
        self.assertIn(st, (401, 403))
        st, _ = _http_request("GET", "/api/v1/dashboard", token=self.super_token)
        self.assertEqual(st, 403)

        # 2026-12-10 20:00 UTC -> 2026-12-11 in Asia/Kolkata, 2026-12-10 in America/New_York
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(dashboard_service, "datetime", _FixedDateTime):
            st1, d1 = _http_request("GET", "/api/v1/dashboard", token=self.viewer1_token)
            st2, d2 = _http_request("GET", "/api/v1/dashboard", token=self.admin2_token)

        self.assertEqual(st1, 200)
        self.assertEqual(d1["students"], 2)
        self.assertEqual(d1["registered_faces"], 1)
        self.assertEqual(d1["today_attendance"], 1)

        self.assertEqual(st2, 200)
        self.assertEqual(d2["students"], 1)
        self.assertEqual(d2["registered_faces"], 1)
        self.assertEqual(d2["today_attendance"], 1)


if __name__ == "__main__":
    unittest.main()
