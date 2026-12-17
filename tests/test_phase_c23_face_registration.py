import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"

import app.main  # noqa: F401
from app.api.auth import login
from app.api.face_registration import (
    _acquire_embedding_sync_lock,
    get_face_status,
    register_face,
    update_face_registration,
)
from app.core.dependencies import (
    get_current_user,
    get_tenant_context,
    get_token_payload,
)
from app.core.security import hash_password
from app.database.session import get_db
from app.models.embedding_sync_change import (
    EMBEDDING_SYNC_LOCK_NAMESPACE,
    EmbeddingSyncChange,
)
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.face_embedding import FaceRegistrationCreate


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


class PhaseC23FaceRegistrationTestCase(unittest.TestCase):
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

        self.st1 = Student(
            id=1,
            institute_id=1,
            roll_number="101",
            name="Student One",
            class_id=1,
            section_id=1,
            status="ACTIVE",
        )
        self.st1_new = Student(
            id=2,
            institute_id=1,
            roll_number="102",
            name="Student Two",
            class_id=1,
            section_id=1,
            status="ACTIVE",
        )
        self.st2 = Student(
            id=3,
            institute_id=2,
            roll_number="101",
            name="Inst2 Student",
            class_id=2,
            section_id=2,
            status="ACTIVE",
        )
        self.db.add_all([self.st1, self.st1_new, self.st2])
        self.db.flush()

        # Pre-existing embedding for student 1 (simulating existing production record)
        self.existing_emb = FaceEmbedding(
            id=1,
            institute_id=1,
            student_id=1,
            embedding="[0.1, 0.2, 0.3]",
            model_version="dlib-128d",
            image_count=5,
            is_active=True,
        )
        self.db.add(self.existing_emb)
        self.db.commit()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def _token(self, email: str) -> str:
        return login(
            LoginRequest(email=email, password="pass1234"),
            response=Response(),
            db=self.db,
        ).access_token

    def _ctx(self, token: str):
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/face/student/1",
                "headers": [(b"authorization", f"Bearer {token}".encode("utf-8"))],
            }
        )
        payload = get_token_payload(
            request=req,
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        )
        user = get_current_user(payload=payload, db=self.db)
        return get_tenant_context(payload=payload, user=user, db=self.db)

    def test_01_unauthenticated_and_platform_tokens_rejected(self):
        for method, path, body in (
            ("POST", "/api/v1/face/register", b"{}"),
            ("GET", "/api/v1/face/student/1", b""),
            ("PUT", "/api/v1/face/student/1", b"{}"),
        ):
            code, _ = asyncio.run(_asgi_request(method, path, body=body))
            self.assertIn(code, (401, 403))

        plat_tok = self._token("super@platform.com")
        for method, path in (
            ("GET", "/api/v1/face/student/1"),
            ("PUT", "/api/v1/face/student/1"),
        ):
            code, _ = asyncio.run(
                _asgi_request(
                    method,
                    path,
                    headers=[(b"authorization", f"Bearer {plat_tok}".encode("utf-8"))],
                )
            )
            self.assertEqual(code, 403)

    def test_02_03_04_cross_institute_face_access_and_mutations_rejected(self):
        ctx2 = self._ctx(self._token("admin2@inst2.com"))

        with self.assertRaises(HTTPException) as status_exc:
            get_face_status(student_id=1, ctx=ctx2, db=self.db)
        self.assertEqual(status_exc.exception.status_code, 404)

        with self.assertRaises(HTTPException) as reg_exc:
            register_face(
                payload=FaceRegistrationCreate(
                    student_id=2, embedding=json.dumps([0.5] * 128), image_count=5
                ),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(reg_exc.exception.status_code, 404)

        with self.assertRaises(HTTPException) as upd_exc:
            update_face_registration(
                student_id=1,
                payload=FaceRegistrationCreate(
                    student_id=1, embedding=json.dumps([0.9] * 128), image_count=5
                ),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(upd_exc.exception.status_code, 404)

        # Existing embedding for student 1 remains intact and active
        self.db.refresh(self.existing_emb)
        self.assertTrue(self.existing_emb.is_active)
        self.assertEqual(self.existing_emb.embedding, "[0.1, 0.2, 0.3]")

    def test_05_06_09_registration_reregistration_model_version_and_sync_changes(self):
        ctx1 = self._ctx(self._token("admin1@inst1.com"))

        # Check status for student 1 (True) and student 2 (False)
        self.assertTrue(get_face_status(student_id=1, ctx=ctx1, db=self.db)["registered"])
        self.assertFalse(get_face_status(student_id=2, ctx=ctx1, db=self.db)["registered"])

        # Register face for student 2 (default model_version="dlib-128d")
        res = register_face(
            payload=FaceRegistrationCreate(
                student_id=2, embedding=json.dumps([0.4] * 128), image_count=5
            ),
            ctx=ctx1,
            db=self.db,
        )
        self.assertEqual(res["message"], "Face registered successfully")

        emb2 = (
            self.db.query(FaceEmbedding)
            .filter(FaceEmbedding.student_id == 2, FaceEmbedding.is_active == True)
            .first()
        )
        self.assertIsNotNone(emb2)
        self.assertEqual(emb2.institute_id, 1)
        self.assertEqual(emb2.model_version, "dlib-128d")

        # Duplicate registration rejected (400)
        with self.assertRaises(HTTPException) as dup:
            register_face(
                payload=FaceRegistrationCreate(
                    student_id=2, embedding=json.dumps([0.4] * 128), image_count=5
                ),
                ctx=ctx1,
                db=self.db,
            )
        self.assertEqual(dup.exception.status_code, 400)

        # Re-register student 1 with explicit supported model_version
        re_res = update_face_registration(
            student_id=1,
            payload=FaceRegistrationCreate(
                student_id=1,
                embedding=json.dumps([0.7] * 128),
                image_count=5,
                model_version="dlib-128d",
            ),
            ctx=ctx1,
            db=self.db,
        )
        self.assertEqual(re_res["message"], "Face re-registered successfully")

        self.db.refresh(self.existing_emb)
        self.assertFalse(self.existing_emb.is_active)

        new_emb1 = (
            self.db.query(FaceEmbedding)
            .filter(FaceEmbedding.student_id == 1, FaceEmbedding.is_active == True)
            .first()
        )
        self.assertIsNotNone(new_emb1)
        self.assertEqual(new_emb1.institute_id, 1)
        self.assertEqual(new_emb1.model_version, "dlib-128d")

        # Sync tombstones recorded for both register and re-register
        sync_rows = (
            self.db.query(EmbeddingSyncChange)
            .order_by(EmbeddingSyncChange.id.asc())
            .all()
        )
        self.assertEqual(len(sync_rows), 2)
        self.assertEqual(sync_rows[0].change_type, "UPSERT")
        self.assertEqual(sync_rows[0].institute_id, 1)
        self.assertEqual(sync_rows[1].model_version, "dlib-128d")

    def test_07_read_only_roles_can_read_status_but_cannot_register_or_update(self):
        for email in ("viewer1@inst1.com", "teacher1@inst1.com", "operator1@inst1.com"):
            tok = self._token(email)
            ctx = self._ctx(tok)
            self.assertTrue(
                get_face_status(student_id=1, ctx=ctx, db=self.db)["registered"]
            )
            for method, path, body in (
                (
                    "POST",
                    "/api/v1/face/register",
                    b'{"student_id":2,"embedding":"[0.1]","image_count":5}',
                ),
                (
                    "PUT",
                    "/api/v1/face/student/1",
                    b'{"student_id":1,"embedding":"[0.1]","image_count":5}',
                ),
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

    def test_08_extra_institute_id_forbidden_and_pg_advisory_lock_invoked(self):
        with self.assertRaises(ValidationError):
            FaceRegistrationCreate(
                student_id=1, embedding="[0.1]", image_count=5, institute_id=999
            )

        mock_db = MagicMock()
        mock_db.get_bind.return_value.dialect.name = "postgresql"
        _acquire_embedding_sync_lock(mock_db, 42)
        mock_db.execute.assert_called_once()
        args, _ = mock_db.execute.call_args
        self.assertIn("pg_advisory_xact_lock", str(args[0]))
        self.assertEqual(
            args[1], {"ns": EMBEDDING_SYNC_LOCK_NAMESPACE, "inst_id": 42}
        )


if __name__ == "__main__":
    unittest.main()
