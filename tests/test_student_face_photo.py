import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
from app.api.students import _resolve_student_face_photo
from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_TENANT,
    create_access_token,
)
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User


def _get_raw(path: str, *, token: str = None):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        async def receive():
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

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50015),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        return response_status, response_headers, b"".join(chunks)

    return asyncio.run(_call())


class TestStudentFacePhoto(unittest.TestCase):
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
        self.tmpdir = tempfile.TemporaryDirectory()
        self.images_root = Path(self.tmpdir.name) / "enrollment_images"
        self.images_root.mkdir(parents=True, exist_ok=True)
        self.env_patch = patch.dict(os.environ, {"ENROLLMENT_IMAGES_DIR": str(self.images_root)})
        self.env_patch.start()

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

            cls_a = Classroom(institute_id=self.inst_a.id, name="Class 10")
            db.add(cls_a)
            db.flush()
            sec_a = Section(institute_id=self.inst_a.id, class_id=cls_a.id, name="A")
            db.add(sec_a)
            db.flush()

            self.stu_with_photos = Student(institute_id=self.inst_a.id, roll_number="A-01", name="Photo Stu", class_id=cls_a.id, section_id=sec_a.id)
            self.stu_no_photos = Student(institute_id=self.inst_a.id, roll_number="A-02", name="NoPhoto Stu", class_id=cls_a.id, section_id=sec_a.id)
            db.add_all([self.stu_with_photos, self.stu_no_photos])
            db.commit()

            self.stu_with_photos_id = self.stu_with_photos.id
            self.stu_no_photos_id = self.stu_no_photos.id

            # Create 5 enrollment photos for stu_with_photos
            stu_dir = self.images_root / f"student_{self.stu_with_photos_id}"
            stu_dir.mkdir(parents=True, exist_ok=True)
            for i in range(1, 6):
                (stu_dir / f"image_{i}.jpg").write_bytes(f"FAKEJPEG-{i}".encode("ascii"))

            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id)
            self.token_teacher_a = create_access_token(str(self.teacher_a.id), self.teacher_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id)
            self.token_platform = create_access_token(str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM)
        finally:
            db.close()

    def tearDown(self):
        self.env_patch.stop()
        self.tmpdir.cleanup()
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_representative_photo_served_with_security_headers_and_audit(self):
        s_list, _, list_raw = _get_raw("/api/v1/students", token=self.token_a)
        self.assertEqual(s_list, 200)
        students = json.loads(list_raw.decode("utf-8"))
        by_id = {s["id"]: s for s in students}
        self.assertTrue(by_id[self.stu_with_photos_id]["has_face_photo"])
        self.assertFalse(by_id[self.stu_no_photos_id]["has_face_photo"])
        self.assertNotIn("FAKEJPEG", list_raw.decode("utf-8"))
        self.assertNotIn(str(self.images_root), list_raw.decode("utf-8"))

        status_code, headers, body = _get_raw(
            f"/api/v1/students/{self.stu_with_photos_id}/face-photo", token=self.token_a
        )
        self.assertEqual(status_code, 200)
        self.assertEqual(headers.get("content-type"), "image/jpeg")
        self.assertEqual(headers.get("cache-control"), "private, no-store, max-age=0")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(body, b"FAKEJPEG-1")

        db = self.SessionLocal()
        try:
            audit = db.query(AuditLog).filter(AuditLog.action == "STUDENT_FACE_PHOTO_VIEWED").first()
            self.assertIsNotNone(audit)
            self.assertEqual(audit.entity_id, str(self.stu_with_photos_id))
        finally:
            db.close()

    def test_student_without_photos_returns_404(self):
        status_code, _, _ = _get_raw(
            f"/api/v1/students/{self.stu_no_photos_id}/face-photo", token=self.token_a
        )
        self.assertEqual(status_code, 404)

    def test_unauthorized_and_cross_institute_rejected(self):
        s_unauth, _, _ = _get_raw(f"/api/v1/students/{self.stu_with_photos_id}/face-photo")
        self.assertEqual(s_unauth, 401)

        for tok in (self.token_teacher_a, self.token_platform):
            s_forb, _, _ = _get_raw(f"/api/v1/students/{self.stu_with_photos_id}/face-photo", token=tok)
            self.assertEqual(s_forb, 403)

        s_cross, _, _ = _get_raw(f"/api/v1/students/{self.stu_with_photos_id}/face-photo", token=self.token_b)
        self.assertEqual(s_cross, 404)

    def test_path_traversal_and_escaping_symlink_blocked(self):
        outside_secret = Path(self.tmpdir.name) / "secret.txt"
        outside_secret.write_text("SECRET", encoding="utf-8")

        evil_dir = self.images_root / "student_999"
        evil_dir.mkdir(parents=True, exist_ok=True)
        (evil_dir / "image_1.jpg").symlink_to(outside_secret)

        self.assertIsNone(_resolve_student_face_photo(999, root_dir=self.images_root))
        self.assertIsNone(_resolve_student_face_photo(-1, root_dir=self.images_root))

        s_trav, _, _ = _get_raw("/api/v1/students/..%2Fsecret/face-photo", token=self.token_a)
        self.assertIn(s_trav, (404, 422))


if __name__ == "__main__":
    unittest.main()
