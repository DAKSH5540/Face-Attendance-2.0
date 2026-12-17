import asyncio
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
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User


def _put_json(path: str, payload: dict, *, token: str = None):
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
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
            "method": "PUT",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50012),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestClassesAndSectionsEdit(unittest.TestCase):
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

            self.cls_a1 = Classroom(institute_id=self.inst_a.id, name="Class 10")
            self.cls_a2 = Classroom(institute_id=self.inst_a.id, name="Class 9")
            self.cls_b1 = Classroom(institute_id=self.inst_b.id, name="Grade 10")
            db.add_all([self.cls_a1, self.cls_a2, self.cls_b1])
            db.flush()

            self.sec_a1_a = Section(institute_id=self.inst_a.id, class_id=self.cls_a1.id, name="A")
            self.sec_a1_b = Section(institute_id=self.inst_a.id, class_id=self.cls_a1.id, name="B")
            self.sec_a2_empty = Section(institute_id=self.inst_a.id, class_id=self.cls_a2.id, name="C")
            self.sec_b1 = Section(institute_id=self.inst_b.id, class_id=self.cls_b1.id, name="X")
            db.add_all([self.sec_a1_a, self.sec_a1_b, self.sec_a2_empty, self.sec_b1])
            db.flush()

            self.student_a = Student(
                institute_id=self.inst_a.id,
                roll_number="10A-01",
                name="Aarav",
                class_id=self.cls_a1.id,
                section_id=self.sec_a1_a.id,
            )
            db.add(self.student_a)
            db.commit()

            self.cls_a1_id = self.cls_a1.id
            self.cls_a2_id = self.cls_a2.id
            self.cls_b1_id = self.cls_b1.id
            self.sec_a1_a_id = self.sec_a1_a.id
            self.sec_a1_b_id = self.sec_a1_b.id
            self.sec_a2_empty_id = self.sec_a2_empty.id
            self.sec_b1_id = self.sec_b1.id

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

    def test_update_class_success_and_duplicate_rejection(self):
        # Rename Class 10 -> Grade 10
        s, data = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "Grade 10"}, token=self.token_a)
        self.assertEqual(s, 200)
        self.assertEqual(data["name"], "Grade 10")

        # Updating same class with same name (different case) succeeds
        s_same, data_same = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "grade 10"}, token=self.token_a)
        self.assertEqual(s_same, 200)
        self.assertEqual(data_same["name"], "grade 10")

        # Duplicate name matching Class 9 fails with 409
        s_dup, _ = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "class 9"}, token=self.token_a)
        self.assertEqual(s_dup, 409)

        # Blank name fails with 422
        s_blank, _ = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "   "}, token=self.token_a)
        self.assertEqual(s_blank, 422)

    def test_update_section_rename_and_class_reassignment_integrity(self):
        # Rename section A (which has a student) within same class -> succeeds
        s, data = _put_json(
            f"/api/v1/sections/{self.sec_a1_a_id}",
            {"name": "Alpha", "class_id": self.cls_a1_id},
            token=self.token_a,
        )
        self.assertEqual(s, 200)
        self.assertEqual(data["name"], "Alpha")

        # Duplicate section name in same class -> 409
        s_dup, _ = _put_json(
            f"/api/v1/sections/{self.sec_a1_b_id}",
            {"name": "alpha", "class_id": self.cls_a1_id},
            token=self.token_a,
        )
        self.assertEqual(s_dup, 409)

        # Reassigning section A (which has a student) to Class 9 -> blocked 409
        s_blocked, data_blocked = _put_json(
            f"/api/v1/sections/{self.sec_a1_a_id}",
            {"name": "Alpha", "class_id": self.cls_a2_id},
            token=self.token_a,
        )
        self.assertEqual(s_blocked, 409)
        self.assertIn("students are assigned", data_blocked["detail"])

        # Reassigning empty section C from Class 9 to Class 10 -> succeeds
        s_move, data_move = _put_json(
            f"/api/v1/sections/{self.sec_a2_empty_id}",
            {"name": "C", "class_id": self.cls_a1_id},
            token=self.token_a,
        )
        self.assertEqual(s_move, 200)
        self.assertEqual(data_move["class_id"], self.cls_a1_id)

        # Nonexistent target class -> 404
        s_bad_cls, _ = _put_json(
            f"/api/v1/sections/{self.sec_a2_empty_id}",
            {"name": "C", "class_id": 99999},
            token=self.token_a,
        )
        self.assertEqual(s_bad_cls, 404)

    def test_cross_institute_and_role_isolation(self):
        # Admin B cannot update Institute A's class or section
        s_cls, _ = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "Hijack"}, token=self.token_b)
        self.assertEqual(s_cls, 404)

        s_sec, _ = _put_json(
            f"/api/v1/sections/{self.sec_a2_empty_id}",
            {"name": "Hijack", "class_id": self.cls_b1_id},
            token=self.token_b,
        )
        self.assertEqual(s_sec, 404)

        # Admin B cannot reassign its own section to Institute A's class
        s_cross_cls, _ = _put_json(
            f"/api/v1/sections/{self.sec_b1_id}",
            {"name": "X", "class_id": self.cls_a1_id},
            token=self.token_b,
        )
        self.assertEqual(s_cross_cls, 404)

        # Teacher and Platform Super Admin forbidden; unauthenticated 401
        for tok in (self.token_teacher_a, self.token_platform):
            s_t, _ = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "Denied"}, token=tok)
            self.assertEqual(s_t, 403)
        s_u, _ = _put_json(f"/api/v1/classes/{self.cls_a1_id}", {"name": "Unauth"})
        self.assertEqual(s_u, 401)


if __name__ == "__main__":
    unittest.main()
