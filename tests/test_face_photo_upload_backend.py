import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from PIL import Image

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
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User


def _make_jpeg_bytes(*, width: int = 120, height: int = 120, with_exif: bool = False) -> bytes:
    img = Image.new("RGB", (width, height), color=(64, 128, 192))
    buf = io.BytesIO()
    if with_exif:
        exif = Image.Exif()
        exif[0x010F] = "TestCameraMaker"
        img.save(buf, format="JPEG", exif=exif)
    else:
        img.save(buf, format="JPEG")
    return buf.getvalue()


def _multipart_photo_request(
    path: str,
    file_bytes: bytes,
    *,
    filename: str = "image_1.jpg",
    content_type: str = "image/jpeg",
    token: str = None,
):
    boundary = f"----TestPhotoBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    headers = [
        (b"content-type", f"multipart/form-data; boundary={boundary}".encode("ascii")),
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
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50016),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, response_headers, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestFacePhotoUploadBackend(unittest.TestCase):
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

            self.stu_a = Student(institute_id=self.inst_a.id, roll_number="A-01", name="Student A", class_id=cls_a.id, section_id=sec_a.id)
            db.add(self.stu_a)
            db.commit()
            self.stu_a_id = self.stu_a.id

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

    def test_valid_upload_strips_exif_stores_atomically_and_audits(self):
        raw_jpeg = _make_jpeg_bytes(with_exif=True)
        s, headers, data = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo",
            raw_jpeg,
            token=self.token_a,
        )
        self.assertEqual(s, 200)
        self.assertEqual(headers.get("cache-control"), "private, no-store, max-age=0")
        self.assertEqual(data["student_id"], self.stu_a_id)
        self.assertNotIn(str(self.images_root), json.dumps(data))

        stored = self.images_root / f"student_{self.stu_a_id}" / "image_1.jpg"
        self.assertTrue(stored.is_file())
        with Image.open(stored) as saved_img:
            self.assertEqual(saved_img.format, "JPEG")
            self.assertEqual(len(saved_img.getexif()), 0)

        db = self.SessionLocal()
        try:
            audit = db.query(AuditLog).filter(AuditLog.action == "STUDENT_FACE_PHOTO_UPLOADED").first()
            self.assertIsNotNone(audit)
            self.assertEqual(audit.institute_id, self.inst_a.id)
            self.assertEqual(audit.entity_id, str(self.stu_a_id))
        finally:
            db.close()

    def test_oversized_and_corrupt_rejected_and_existing_preserved(self):
        # First upload a valid photo
        good_jpeg = _make_jpeg_bytes(width=100, height=100)
        s1, _, _ = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo", good_jpeg, token=self.token_a
        )
        self.assertEqual(s1, 200)
        stored = self.images_root / f"student_{self.stu_a_id}" / "image_1.jpg"
        original_bytes = stored.read_bytes()

        # Oversized (>2 MB) -> 413, existing photo preserved
        oversized = b"A" * (2 * 1024 * 1024 + 10)
        s_big, _, _ = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo", oversized, token=self.token_a
        )
        self.assertEqual(s_big, 413)
        self.assertEqual(stored.read_bytes(), original_bytes)

        # Corrupt payload -> 422, existing photo preserved
        s_bad, _, _ = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo", b"not-an-image", token=self.token_a
        )
        self.assertEqual(s_bad, 422)
        self.assertEqual(stored.read_bytes(), original_bytes)

    def test_unauthorized_cross_institute_and_invalid_student_rejected(self):
        good_jpeg = _make_jpeg_bytes()

        s_unauth, _, _ = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo", good_jpeg
        )
        self.assertEqual(s_unauth, 401)

        for tok in (self.token_teacher_a, self.token_platform):
            s_forb, _, _ = _multipart_photo_request(
                f"/api/v1/face/student/{self.stu_a_id}/photo", good_jpeg, token=tok
            )
            self.assertEqual(s_forb, 403)

        s_cross, _, _ = _multipart_photo_request(
            f"/api/v1/face/student/{self.stu_a_id}/photo", good_jpeg, token=self.token_b
        )
        self.assertEqual(s_cross, 404)

        s_neg, _, _ = _multipart_photo_request(
            "/api/v1/face/student/-1/photo", good_jpeg, token=self.token_a
        )
        self.assertEqual(s_neg, 404)


if __name__ == "__main__":
    unittest.main()
