import asyncio
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401
from app.api.auth import login
from app.api.dashboard import get_dashboard
from app.core.dependencies import (
    get_current_user,
    get_tenant_context,
    get_token_payload,
)
from app.core.security import hash_password
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.dashboard import DashboardResponse


async def _asgi_request(method: str, path: str, headers: list = None):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    async def receive():
        return {"type": "http.disconnect"}

    status_code = None
    resp_body = bytearray()

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            resp_body.extend(message.get("body", b""))

    await app.main.app(scope, receive, send)
    return status_code, resp_body.decode("utf-8")


class PhaseC24DashboardTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        Institute.__table__.create(self.engine)
        InstituteMembership.__table__.create(self.engine)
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
        FaceEmbedding.__table__.create(self.engine)
        Attendance.__table__.create(self.engine)

        SessionTesting = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        self.db = SessionTesting()

        def _override_get_db():
            try:
                yield self.db
            finally:
                pass

        app.main.app.dependency_overrides[get_db] = _override_get_db

        # Institute 1 in Asia/Kolkata, Institute 2 in America/New_York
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
        self.admin1 = User(
            id=1,
            name="Admin 1",
            email="admin1@inst1.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.admin2 = User(
            id=2,
            name="Admin 2",
            email="admin2@inst2.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.viewer1 = User(
            id=3,
            name="Viewer 1",
            email="viewer1@inst1.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.super_admin = User(
            id=4,
            name="Super Admin",
            email="super@platform.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=True,
            is_active=True,
            token_version=1,
        )
        self.db.add_all(
            [
                self.inst1,
                self.inst2,
                self.admin1,
                self.admin2,
                self.viewer1,
                self.super_admin,
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(
                    user_id=1, institute_id=1, role="INSTITUTE_ADMIN", is_active=True
                ),
                InstituteMembership(
                    user_id=2, institute_id=2, role="INSTITUTE_ADMIN", is_active=True
                ),
                InstituteMembership(
                    user_id=3, institute_id=1, role="VIEWER", is_active=True
                ),
            ]
        )
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO classes (id, institute_id, name) VALUES "
                    "(1, 1, 'Class 10'), (2, 2, 'Class 10')"
                )
            )
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="A", class_id=1),
                Section(id=2, institute_id=2, name="A", class_id=2),
            ]
        )
        self.db.flush()

        # Institute 1: 2 students, 1 active embedding (+1 inactive), 2 attendance on 2026-12-11
        # Institute 2: 3 students, 2 active embeddings, 1 attendance on 2026-12-10
        self.db.add_all(
            [
                Student(
                    id=1, institute_id=1, roll_number="101", name="S1", class_id=1, section_id=1
                ),
                Student(
                    id=2, institute_id=1, roll_number="102", name="S2", class_id=1, section_id=1
                ),
                Student(
                    id=3, institute_id=2, roll_number="201", name="S3", class_id=2, section_id=2
                ),
                Student(
                    id=4, institute_id=2, roll_number="202", name="S4", class_id=2, section_id=2
                ),
                Student(
                    id=5, institute_id=2, roll_number="203", name="S5", class_id=2, section_id=2
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                FaceEmbedding(
                    id=1,
                    institute_id=1,
                    student_id=1,
                    embedding="[0.1]",
                    model_version="dlib-128d",
                    is_active=True,
                ),
                FaceEmbedding(
                    id=2,
                    institute_id=1,
                    student_id=2,
                    embedding="[0.2]",
                    model_version="dlib-128d",
                    is_active=False,
                ),
                FaceEmbedding(
                    id=3,
                    institute_id=2,
                    student_id=3,
                    embedding="[0.3]",
                    model_version="dlib-128d",
                    is_active=True,
                ),
                FaceEmbedding(
                    id=4,
                    institute_id=2,
                    student_id=4,
                    embedding="[0.4]",
                    model_version="dlib-128d",
                    is_active=True,
                ),
            ]
        )
        self.db.add_all(
            [
                Attendance(
                    id=1,
                    institute_id=1,
                    student_id=1,
                    attendance_date=date(2026, 12, 11),
                ),
                Attendance(
                    id=2,
                    institute_id=1,
                    student_id=2,
                    attendance_date=date(2026, 12, 11),
                ),
                Attendance(
                    id=3,
                    institute_id=1,
                    student_id=1,
                    attendance_date=date(2026, 12, 10),
                ),
                Attendance(
                    id=4,
                    institute_id=2,
                    student_id=3,
                    attendance_date=date(2026, 12, 10),
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def _token(self, email: str) -> str:
        return login(LoginRequest(email=email, password="pass1234"), db=self.db).access_token

    def _ctx(self, token: str):
        payload = get_token_payload(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
        user = get_current_user(payload=payload, db=self.db)
        return get_tenant_context(payload=payload, user=user, db=self.db)

    def test_01_unauthenticated_invalid_and_platform_tokens_rejected(self):
        code, _ = asyncio.run(_asgi_request("GET", "/api/v1/dashboard"))
        self.assertIn(code, (401, 403))

        bad_code, _ = asyncio.run(
            _asgi_request(
                "GET",
                "/api/v1/dashboard",
                headers=[(b"authorization", b"Bearer invalid.jwt.token")],
            )
        )
        self.assertEqual(bad_code, 401)

        plat_tok = self._token("super@platform.com")
        plat_code, _ = asyncio.run(
            _asgi_request(
                "GET",
                "/api/v1/dashboard",
                headers=[(b"authorization", f"Bearer {plat_tok}".encode("utf-8"))],
            )
        )
        self.assertEqual(plat_code, 403)

    def test_02_tenant_scoped_statistics_and_institute_timezone(self):
        ctx1 = self._ctx(self._token("admin1@inst1.com"))
        ctx2 = self._ctx(self._token("admin2@inst2.com"))
        ctx1_viewer = self._ctx(self._token("viewer1@inst1.com"))

        # 2026-12-10 20:00:00 UTC == 2026-12-11 01:30:00 Asia/Kolkata == 2026-12-10 15:00:00 America/New_York
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc.astimezone(tz) if tz is not None else fixed_utc

        with patch("app.services.dashboard_service.datetime", _FixedDateTime):
            d1 = get_dashboard(ctx=ctx1, db=self.db)
            d2 = get_dashboard(ctx=ctx2, db=self.db)
            d1_v = get_dashboard(ctx=ctx1_viewer, db=self.db)

        # Institute 1 (Asia/Kolkata -> 2026-12-11): 2 students, 1 active face, 2 today_attendance
        self.assertEqual(d1["students"], 2)
        self.assertEqual(d1["registered_faces"], 1)
        self.assertEqual(d1["today_attendance"], 2)
        self.assertEqual(d1["unknown_faces"], 0)
        self.assertEqual(d1["recent_attendance"], [])
        self.assertEqual(d1, d1_v)

        # Institute 2 (America/New_York -> 2026-12-10): 3 students, 2 active faces, 1 today_attendance
        self.assertEqual(d2["students"], 3)
        self.assertEqual(d2["registered_faces"], 2)
        self.assertEqual(d2["today_attendance"], 1)
        self.assertEqual(d2["unknown_faces"], 0)
        self.assertEqual(d2["recent_attendance"], [])

        # Validate schema compatibility with DashboardResponse
        parsed = DashboardResponse(**d1)
        self.assertEqual(parsed.students, 2)


if __name__ == "__main__":
    unittest.main()
