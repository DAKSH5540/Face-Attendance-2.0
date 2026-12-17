import asyncio
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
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
from app.api.auth import login
from app.api.students import (
    create_student,
    delete_student,
    get_student,
    get_students,
    update_student,
)
from app.core.dependencies import (
    get_current_user,
    get_tenant_context,
    get_token_payload,
)
from app.core.security import hash_password
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.embedding_sync_change import EmbeddingSyncChange
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.student_sync_change import StudentSyncChange
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.student import StudentCreate, StudentUpdate


async def _asgi_request(method: str, path: str, headers: list = None, body: bytes = b""):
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


class PhaseC22StudentsTestCase(unittest.TestCase):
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
        EmbeddingSyncChange.__table__.create(self.engine)
        StudentSyncChange.__table__.create(self.engine)
        Device.__table__.create(self.engine)
        AuditLog.__table__.create(self.engine)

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

        # Classes & sections for Institute 1 and Institute 2
        self.c1 = Classroom(id=1, institute_id=1, name="Class 10")
        self.c2 = Classroom(id=2, institute_id=2, name="Class 10")
        self.db.add_all([self.c1, self.c2])
        self.db.flush()

        self.s1 = Section(id=1, institute_id=1, name="Section A", class_id=1)
        self.s2 = Section(id=2, institute_id=2, name="Section A", class_id=2)
        self.s1_other = Section(id=3, institute_id=1, name="Section B", class_id=1)
        self.db.add_all([self.s1, self.s2, self.s1_other])
        self.db.flush()

        # Existing Institute 1 student
        self.st1 = Student(
            id=1,
            institute_id=1,
            roll_number="101",
            name="Aarav Sharma",
            class_id=1,
            section_id=1,
            parent_name="Parent 1",
            parent_phone="9999999999",
            status="ACTIVE",
        )
        self.db.add(self.st1)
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

    def test_01_unauthenticated_and_platform_tokens_rejected(self):
        for method, path, body in (
            ("GET", "/api/v1/students", b""),
            ("POST", "/api/v1/students", b"{}"),
            ("GET", "/api/v1/students/1", b""),
            ("PUT", "/api/v1/students/1", b"{}"),
            ("DELETE", "/api/v1/students/1", b""),
        ):
            code, _ = asyncio.run(_asgi_request(method, path, body=body))
            self.assertIn(code, (401, 403))

        plat_tok = self._token("super@platform.com")
        for method, path, body in (
            ("GET", "/api/v1/students", b""),
            ("GET", "/api/v1/students/1", b""),
            ("DELETE", "/api/v1/students/1", b""),
        ):
            code, _ = asyncio.run(
                _asgi_request(
                    method,
                    path,
                    headers=[(b"authorization", f"Bearer {plat_tok}".encode("utf-8"))],
                    body=body,
                )
            )
            self.assertEqual(code, 403)

    def test_02_03_cross_institute_listing_retrieval_update_delete_blocked(self):
        ctx1 = self._ctx(self._token("admin1@inst1.com"))
        ctx2 = self._ctx(self._token("admin2@inst2.com"))

        # Institute 1 sees its existing student; Institute 2 sees empty list
        self.assertEqual(
            [s.id for s in get_students(search=None, page=1, limit=10, ctx=ctx1, db=self.db)],
            [1],
        )
        self.assertEqual(
            get_students(search=None, page=1, limit=10, ctx=ctx2, db=self.db), []
        )

        # Cross-institute GET /students/1 -> 404
        with self.assertRaises(HTTPException) as get_exc:
            get_student(student_id=1, ctx=ctx2, db=self.db)
        self.assertEqual(get_exc.exception.status_code, 404)

        # Cross-institute PUT /students/1 -> 404
        with self.assertRaises(HTTPException) as put_exc:
            update_student(
                student_id=1,
                payload=StudentUpdate(
                    roll_number="101",
                    name="Hijacked",
                    class_id=2,
                    section_id=2,
                    parent_name="X",
                    parent_phone="000",
                ),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(put_exc.exception.status_code, 404)

        # Cross-institute DELETE /students/1 -> 404
        with self.assertRaises(HTTPException) as del_exc:
            delete_student(student_id=1, ctx=ctx2, db=self.db)
        self.assertEqual(del_exc.exception.status_code, 404)

        # Institute 1's student remains intact
        self.db.refresh(self.st1)
        self.assertEqual(self.st1.name, "Aarav Sharma")
        self.assertEqual(self.st1.status, "ACTIVE")

    def test_04_cross_institute_class_and_section_references_rejected(self):
        ctx2 = self._ctx(self._token("admin2@inst2.com"))

        # Institute 2 trying to use Institute 1's class_id=1
        with self.assertRaises(HTTPException) as bad_cls:
            create_student(
                payload=StudentCreate(
                    roll_number="201",
                    name="Bob",
                    class_id=1,
                    section_id=2,
                    parent_name="P",
                    parent_phone="111",
                ),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(bad_cls.exception.status_code, 404)

        # Institute 2 trying to use Institute 1's section_id=1 with its own class_id=2
        with self.assertRaises(HTTPException) as bad_sec:
            create_student(
                payload=StudentCreate(
                    roll_number="201",
                    name="Bob",
                    class_id=2,
                    section_id=1,
                    parent_name="P",
                    parent_phone="111",
                ),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(bad_sec.exception.status_code, 404)

    def test_05_06_roll_number_uniqueness_per_institute_and_same_roll_across_institutes(self):
        ctx1 = self._ctx(self._token("admin1@inst1.com"))
        ctx2 = self._ctx(self._token("admin2@inst2.com"))

        # Duplicate roll_number "101" within Institute 1 -> 409
        with self.assertRaises(HTTPException) as dup1:
            create_student(
                payload=StudentCreate(
                    roll_number="101",
                    name="Dup Student",
                    class_id=1,
                    section_id=1,
                    parent_name="P",
                    parent_phone="111",
                ),
                ctx=ctx1,
                db=self.db,
            )
        self.assertEqual(dup1.exception.status_code, 409)

        # Same roll_number "101" in Institute 2 succeeds at application level
        st2 = create_student(
            payload=StudentCreate(
                roll_number="101",
                name="Inst2 Student",
                class_id=2,
                section_id=2,
                parent_name="P2",
                parent_phone="222",
            ),
            ctx=ctx2,
            db=self.db,
        )
        self.assertEqual(st2.institute_id, 2)
        self.assertEqual(st2.roll_number, "101")

        # Create second student in Institute 1 with roll "102", then try updating to "101" -> 409
        st1_b = create_student(
            payload=StudentCreate(
                roll_number="102",
                name="Second Inst1",
                class_id=1,
                section_id=3,
                parent_name="P",
                parent_phone="333",
            ),
            ctx=ctx1,
            db=self.db,
        )
        with self.assertRaises(HTTPException) as dup_upd:
            update_student(
                student_id=st1_b.id,
                payload=StudentUpdate(
                    roll_number="101",
                    name="Second Inst1",
                    class_id=1,
                    section_id=3,
                    parent_name="P",
                    parent_phone="333",
                ),
                ctx=ctx1,
                db=self.db,
            )
        self.assertEqual(dup_upd.exception.status_code, 409)

        # Updating st1_b keeping its own roll_number "102" succeeds
        updated = update_student(
            student_id=st1_b.id,
            payload=StudentUpdate(
                roll_number="102",
                name="Second Inst1 Updated",
                class_id=1,
                section_id=1,
                parent_name="P",
                parent_phone="333",
            ),
            ctx=ctx1,
            db=self.db,
        )
        self.assertEqual(updated.name, "Second Inst1 Updated")
        self.assertEqual(updated.section_id, 1)

    def test_07_read_only_roles_can_read_but_cannot_write(self):
        for email in ("viewer1@inst1.com", "teacher1@inst1.com", "operator1@inst1.com"):
            tok = self._token(email)
            ctx = self._ctx(tok)
            self.assertEqual(
                len(get_students(search=None, page=1, limit=10, ctx=ctx, db=self.db)), 1
            )
            self.assertEqual(get_student(student_id=1, ctx=ctx, db=self.db).id, 1)

            for method, path, body in (
                (
                    "POST",
                    "/api/v1/students",
                    b'{"roll_number":"999","name":"X","class_id":1,"section_id":1}',
                ),
                (
                    "PUT",
                    "/api/v1/students/1",
                    b'{"roll_number":"101","name":"X","class_id":1,"section_id":1}',
                ),
                ("DELETE", "/api/v1/students/1", b""),
            ):
                code, _ = asyncio.run(
                    _asgi_request(
                        method,
                        path,
                        headers=[
                            (b"authorization", f"Bearer {tok}".encode("utf-8")),
                            (b"content-type", b"application/json"),
                        ],
                        body=body,
                    )
                )
                self.assertEqual(code, 403)

    def test_08_search_pagination_soft_delete_and_schema_forbid(self):
        ctx1 = self._ctx(self._token("admin1@inst1.com"))
        st_b = create_student(
            payload=StudentCreate(
                roll_number="103",
                name="Priya Verma",
                class_id=1,
                section_id=1,
                parent_name="P",
                parent_phone="444",
            ),
            ctx=ctx1,
            db=self.db,
        )

        # Search
        found = get_students(search="Priya", page=1, limit=10, ctx=ctx1, db=self.db)
        self.assertEqual([s.id for s in found], [st_b.id])

        # Soft delete
        del_res = delete_student(student_id=st_b.id, ctx=ctx1, db=self.db)
        self.assertEqual(del_res["message"], "Student deactivated successfully")
        self.db.refresh(st_b)
        self.assertEqual(st_b.status, "INACTIVE")

        # Extra institute_id in payload rejected
        with self.assertRaises(ValidationError):
            StudentCreate(
                roll_number="104",
                name="X",
                class_id=1,
                section_id=1,
                institute_id=999,
            )


if __name__ == "__main__":
    unittest.main()
