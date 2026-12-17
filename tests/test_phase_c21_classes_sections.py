import asyncio
import json
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401
from app.api.auth import login
from app.api.classes import create_class, get_classes
from app.api.sections import create_section, get_sections
from app.core.dependencies import (
    get_current_user,
    get_tenant_context,
    get_token_payload,
    require_roles,
)
from app.core.security import hash_password
from app.database.session import get_db
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.classroom import ClassroomCreate
from app.schemas.section import SectionCreate


async def _asgi_request(method: str, path: str, headers: list = None, body: bytes = b""):
    """Minimal ASGI caller (no httpx dependency required) to verify HTTP auth status codes."""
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
    return status_code, resp_body.decode("utf-8")


class PhaseC21ClassesSectionsTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        Institute.__table__.create(self.engine)
        InstituteMembership.__table__.create(self.engine)
        # Create SQLite classes table without legacy global UNIQUE(name) so
        # per-institute duplicate-name behavior (post-Migration 3) can be tested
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

        self.inst1 = Institute(
            id=1,
            name="Lovely Professional University",
            slug="lovely-professional-university",
            email="eca@gmail.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
        )
        self.inst2 = Institute(
            id=2,
            name="Second Institute",
            slug="second-institute",
            email="two@inst.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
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
        self.teacher1 = User(
            id=4,
            name="Teacher 1",
            email="teacher1@inst1.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.operator1 = User(
            id=5,
            name="Operator 1",
            email="operator1@inst1.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.super_admin = User(
            id=6,
            name="Platform Super Admin",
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
                self.teacher1,
                self.operator1,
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
                InstituteMembership(
                    user_id=4, institute_id=1, role="TEACHER", is_active=True
                ),
                InstituteMembership(
                    user_id=5,
                    institute_id=1,
                    role="ATTENDANCE_OPERATOR",
                    is_active=True,
                ),
            ]
        )
        # Seed pre-existing Institute 1 class and section
        self.existing_c1 = Classroom(id=1, institute_id=1, name="Existing Class 10")
        self.db.add(self.existing_c1)
        self.db.flush()
        self.existing_s1 = Section(
            id=1, institute_id=1, name="Existing Section A", class_id=1
        )
        self.db.add(self.existing_s1)
        self.db.commit()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def _token(self, email: str, password: str = "pass1234") -> str:
        return login(LoginRequest(email=email, password=password), db=self.db).access_token

    def _ctx(self, token: str):
        payload = get_token_payload(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
        user = get_current_user(payload=payload, db=self.db)
        return get_tenant_context(payload=payload, user=user, db=self.db)

    def test_01_02_unauthenticated_class_and_section_requests_rejected(self):
        for method, path, body in (
            ("GET", "/api/v1/classes", b""),
            ("POST", "/api/v1/classes", b'{"name":"X"}'),
            ("GET", "/api/v1/sections", b""),
            ("POST", "/api/v1/sections", b'{"name":"A","class_id":1}'),
        ):
            status_code, _ = asyncio.run(
                _asgi_request(
                    method,
                    path,
                    headers=[(b"content-type", b"application/json")],
                    body=body,
                )
            )
            self.assertIn(status_code, (401, 403))

    def test_03_04_05_06_09_tenant_isolation_and_same_names_across_institutes(self):
        t1 = self._token("admin1@inst1.com")
        t2 = self._token("admin2@inst2.com")
        ctx1 = self._ctx(t1)
        ctx2 = self._ctx(t2)

        # Existing Institute 1 records visible to Institute 1, hidden from Institute 2
        c1_initial = get_classes(ctx=ctx1, db=self.db)
        self.assertEqual([c.name for c in c1_initial], ["Existing Class 10"])
        self.assertEqual(get_classes(ctx=ctx2, db=self.db), [])

        s1_initial = get_sections(class_id=None, ctx=ctx1, db=self.db)
        self.assertEqual([s.name for s in s1_initial], ["Existing Section A"])
        self.assertEqual(get_sections(class_id=None, ctx=ctx2, db=self.db), [])

        # Both institutes can create a class with the same name "Grade 12"
        res1 = create_class(
            payload=ClassroomCreate(name="Grade 12"), ctx=ctx1, db=self.db
        )
        res2 = create_class(
            payload=ClassroomCreate(name="Grade 12"), ctx=ctx2, db=self.db
        )
        self.assertEqual(res1["institute_id"], 1)
        self.assertEqual(res2["institute_id"], 2)

        # Duplicate class name within same institute -> 409
        with self.assertRaises(HTTPException) as dup_cls:
            create_class(
                payload=ClassroomCreate(name="grade 12"), ctx=ctx1, db=self.db
            )
        self.assertEqual(dup_cls.exception.status_code, 409)

        # Both institutes can create a section with the same name under their own classes
        sec1 = create_section(
            payload=SectionCreate(name="Section B", class_id=res1["id"]),
            ctx=ctx1,
            db=self.db,
        )
        sec2 = create_section(
            payload=SectionCreate(name="Section B", class_id=res2["id"]),
            ctx=ctx2,
            db=self.db,
        )
        self.assertEqual(sec1["institute_id"], 1)
        self.assertEqual(sec2["institute_id"], 2)

        # Duplicate section in same institute + class -> 409
        with self.assertRaises(HTTPException) as dup_sec:
            create_section(
                payload=SectionCreate(name="section b", class_id=res1["id"]),
                ctx=ctx1,
                db=self.db,
            )
        self.assertEqual(dup_sec.exception.status_code, 409)

        # Filtered GET /sections?class_id=... works within institute, 404 for foreign class
        inst1_filtered = get_sections(class_id=res1["id"], ctx=ctx1, db=self.db)
        self.assertEqual(len(inst1_filtered), 1)
        with self.assertRaises(HTTPException) as foreign_filter:
            get_sections(class_id=res1["id"], ctx=ctx2, db=self.db)
        self.assertEqual(foreign_filter.exception.status_code, 404)

    def test_07_cross_institute_class_id_rejected_on_section_create(self):
        ctx2 = self._ctx(self._token("admin2@inst2.com"))
        with self.assertRaises(HTTPException) as exc:
            create_section(
                payload=SectionCreate(name="Hijack", class_id=1),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(exc.exception.status_code, 404)

    def test_08_read_only_roles_can_read_but_cannot_create(self):
        for email in ("viewer1@inst1.com", "teacher1@inst1.com", "operator1@inst1.com"):
            tok = self._token(email)
            ctx = self._ctx(tok)
            # Read allowed
            self.assertEqual(len(get_classes(ctx=ctx, db=self.db)), 1)
            self.assertEqual(
                len(get_sections(class_id=None, ctx=ctx, db=self.db)), 1
            )
            # Create blocked with 403 via HTTP ASGI
            for path, body in (
                ("/api/v1/classes", b'{"name":"Blocked"}'),
                ("/api/v1/sections", b'{"name":"Blocked","class_id":1}'),
            ):
                status_code, _ = asyncio.run(
                    _asgi_request(
                        "POST",
                        path,
                        headers=[
                            (b"authorization", f"Bearer {tok}".encode("utf-8")),
                            (b"content-type", b"application/json"),
                        ],
                        body=body,
                    )
                )
                self.assertEqual(status_code, 403)

    def test_10_platform_token_cannot_access_tenant_endpoints(self):
        plat_tok = self._token("super@platform.com")
        for method, path, body in (
            ("GET", "/api/v1/classes", b""),
            ("POST", "/api/v1/classes", b'{"name":"Plat"}'),
            ("GET", "/api/v1/sections", b""),
            ("POST", "/api/v1/sections", b'{"name":"Plat","class_id":1}'),
        ):
            status_code, _ = asyncio.run(
                _asgi_request(
                    method,
                    path,
                    headers=[
                        (b"authorization", f"Bearer {plat_tok}".encode("utf-8")),
                        (b"content-type", b"application/json"),
                    ],
                    body=body,
                )
            )
            self.assertEqual(status_code, 403)

    def test_11_extra_fields_forbidden_on_schemas(self):
        with self.assertRaises(ValidationError):
            ClassroomCreate(name="Test", institute_id=999)
        with self.assertRaises(ValidationError):
            SectionCreate(name="Test", class_id=1, institute_id=999)


if __name__ == "__main__":
    unittest.main()
