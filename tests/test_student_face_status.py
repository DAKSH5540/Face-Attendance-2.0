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
from app.models.face_embedding import FaceEmbedding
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
            "client": ("127.0.0.1", 50014),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestStudentFaceStatus(unittest.TestCase):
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
            self.super_admin = User(name="Super", email="super@platform.edu", password_hash=hash_password("Pass123!"), is_active=True, is_platform_super_admin=True)
            db.add_all([self.admin_a, self.admin_b, self.super_admin])
            db.flush()

            db.add_all([
                InstituteMembership(user_id=self.admin_a.id, institute_id=self.inst_a.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.admin_b.id, institute_id=self.inst_b.id, role="INSTITUTE_ADMIN", is_active=True),
            ])

            cls_a = Classroom(institute_id=self.inst_a.id, name="Class 10")
            cls_b = Classroom(institute_id=self.inst_b.id, name="Grade 10")
            db.add_all([cls_a, cls_b])
            db.flush()

            sec_a = Section(institute_id=self.inst_a.id, class_id=cls_a.id, name="A")
            sec_b = Section(institute_id=self.inst_b.id, class_id=cls_b.id, name="X")
            db.add_all([sec_a, sec_b])
            db.flush()

            self.stu_reg = Student(institute_id=self.inst_a.id, roll_number="A-01", name="Registered Stu", class_id=cls_a.id, section_id=sec_a.id)
            self.stu_unreg = Student(institute_id=self.inst_a.id, roll_number="A-02", name="Unregistered Stu", class_id=cls_a.id, section_id=sec_a.id)
            self.stu_rereg_inactive = Student(institute_id=self.inst_a.id, roll_number="A-03", name="Inactive Emb Stu", class_id=cls_a.id, section_id=sec_a.id)
            self.stu_rereg_legacy = Student(institute_id=self.inst_a.id, roll_number="A-04", name="Legacy Model Stu", class_id=cls_a.id, section_id=sec_a.id)
            self.stu_b = Student(institute_id=self.inst_b.id, roll_number="B-01", name="Beta Stu", class_id=cls_b.id, section_id=sec_b.id)
            db.add_all([self.stu_reg, self.stu_unreg, self.stu_rereg_inactive, self.stu_rereg_legacy, self.stu_b])
            db.flush()

            vec_128 = json.dumps([0.1] * 128)
            db.add_all([
                FaceEmbedding(institute_id=self.inst_a.id, student_id=self.stu_reg.id, embedding=vec_128, model_version="dlib-128d", image_count=5, is_active=True),
                FaceEmbedding(institute_id=self.inst_a.id, student_id=self.stu_rereg_inactive.id, embedding=vec_128, model_version="dlib-128d", image_count=5, is_active=False),
                FaceEmbedding(institute_id=self.inst_a.id, student_id=self.stu_rereg_legacy.id, embedding=vec_128, model_version="legacy-512d", image_count=3, is_active=True),
            ])
            db.commit()

            self.stu_reg_id = self.stu_reg.id
            self.stu_unreg_id = self.stu_unreg.id
            self.stu_rereg_inactive_id = self.stu_rereg_inactive.id
            self.stu_rereg_legacy_id = self.stu_rereg_legacy.id

            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id)
            self.token_platform = create_access_token(str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM)
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_list_and_detail_face_statuses_and_no_embedding_leak(self):
        s, rows = _get_json("/api/v1/students", query_string="limit=20", token=self.token_a)
        self.assertEqual(s, 200)
        by_id = {r["id"]: r for r in rows}

        self.assertEqual(by_id[self.stu_reg_id]["face_registration_status"], "REGISTERED")
        self.assertTrue(by_id[self.stu_reg_id]["face_registered"])
        self.assertEqual(by_id[self.stu_reg_id]["face_model_version"], "dlib-128d")
        self.assertEqual(by_id[self.stu_reg_id]["face_image_count"], 5)
        self.assertNotIn("embedding", by_id[self.stu_reg_id])

        self.assertEqual(by_id[self.stu_unreg_id]["face_registration_status"], "NOT_REGISTERED")
        self.assertFalse(by_id[self.stu_unreg_id]["face_registered"])
        self.assertIsNone(by_id[self.stu_unreg_id]["face_model_version"])

        self.assertEqual(by_id[self.stu_rereg_inactive_id]["face_registration_status"], "RE_REGISTRATION_REQUIRED")
        self.assertFalse(by_id[self.stu_rereg_inactive_id]["face_registered"])

        self.assertEqual(by_id[self.stu_rereg_legacy_id]["face_registration_status"], "RE_REGISTRATION_REQUIRED")
        self.assertFalse(by_id[self.stu_rereg_legacy_id]["face_registered"])

        s_det, det = _get_json(f"/api/v1/students/{self.stu_reg_id}", token=self.token_a)
        self.assertEqual(s_det, 200)
        self.assertEqual(det["face_registration_status"], "REGISTERED")
        self.assertNotIn("embedding", det)

    def test_face_status_filter_and_summary_counts(self):
        s_sum, summary = _get_json("/api/v1/students/face-status/summary", token=self.token_a)
        self.assertEqual(s_sum, 200)
        self.assertEqual(summary, {
            "total_students": 4,
            "registered_count": 1,
            "not_registered_count": 1,
            "re_registration_required_count": 2,
        })

        for status_val, expected_ids in (
            ("REGISTERED", {self.stu_reg_id}),
            ("NOT_REGISTERED", {self.stu_unreg_id}),
            ("RE_REGISTRATION_REQUIRED", {self.stu_rereg_inactive_id, self.stu_rereg_legacy_id}),
        ):
            s, rows = _get_json("/api/v1/students", query_string=f"face_status={status_val}", token=self.token_a)
            self.assertEqual(s, 200)
            self.assertEqual({r["id"] for r in rows}, expected_ids)

        s_bad, _ = _get_json("/api/v1/students", query_string="face_status=UNKNOWN", token=self.token_a)
        self.assertEqual(s_bad, 400)

    def test_tenant_isolation_and_unauthorized_access(self):
        # Institute B sees only its own 1 unregistered student
        s_b, summary_b = _get_json("/api/v1/students/face-status/summary", token=self.token_b)
        self.assertEqual(s_b, 200)
        self.assertEqual(summary_b["total_students"], 1)
        self.assertEqual(summary_b["not_registered_count"], 1)

        # Institute B cannot inspect Institute A's student detail
        s_cross, _ = _get_json(f"/api/v1/students/{self.stu_reg_id}", token=self.token_b)
        self.assertEqual(s_cross, 404)

        # Platform super admin & unauthenticated rejected
        s_plat, _ = _get_json("/api/v1/students/face-status/summary", token=self.token_platform)
        self.assertEqual(s_plat, 403)
        s_unauth, _ = _get_json("/api/v1/students/face-status/summary")
        self.assertEqual(s_unauth, 401)


if __name__ == "__main__":
    unittest.main()
