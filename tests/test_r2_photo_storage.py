import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from PIL import Image
from sqlalchemy import BigInteger, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("ALGORITHM", "HS256")
os.environ.setdefault("ACCESS_TOKEN_EXPIRE_MINUTES", "30")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test_r2_photo_storage_unused.db")

import app.main  # noqa: E402
from app.core.auth import TOKEN_SCOPE_TENANT, create_access_token  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.core.storage import (  # noqa: E402
    LocalEnrollmentPhotoStorage,
    S3CompatiblePhotoStorage,
    StorageBackendError,
    StorageConfigurationError,
    build_student_photo_key,
    get_enrollment_photo_storage,
)
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.models.classroom import Classroom  # noqa: E402
from app.models.institute import Institute  # noqa: E402
from app.models.institute_membership import InstituteMembership  # noqa: E402
from app.models.section import Section  # noqa: E402
from app.models.student import Student  # noqa: E402
from app.models.user import User  # noqa: E402


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(25, 110, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _asgi_request(
    method: str,
    path: str,
    *,
    token: Optional[str] = None,
    body: bytes = b"",
    content_type: Optional[str] = None,
):
    headers: list[tuple[bytes, bytes]] = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if content_type:
        headers.append((b"content-type", content_type.encode("utf-8")))
    if body:
        headers.append((b"content-length", str(len(body)).encode("utf-8")))

    async def _call():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        resp_status = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def send(msg):
            nonlocal resp_status, resp_headers
            if msg["type"] == "http.response.start":
                resp_status = msg["status"]
                resp_headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in msg.get("headers", [])
                }
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        return resp_status, resp_headers, b"".join(chunks)

    return asyncio.run(_call())


def _build_multipart(field: str, filename: str, data: bytes, mime: str) -> tuple[bytes, str]:
    boundary = "----FaceAttendanceR2TestBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


class _FakeS3Body:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closed = False

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        self.closed = True


class _FakeClientError(Exception):
    def __init__(self, code: str, status_code: int) -> None:
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        }


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}
        self.presign_called = False
        self.fail_on: Optional[str] = None

    def generate_presigned_url(self, *args, **kwargs):
        self.presign_called = True
        raise AssertionError("Public or presigned URLs must never be generated")

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str):
        if self.fail_on == "put_object":
            raise RuntimeError("R2 connection refused")
        self.objects[(Bucket, Key)] = {
            "Body": Body,
            "ContentType": ContentType,
        }
        return {"ETag": '"fake"'}

    def get_object(self, *, Bucket: str, Key: str):
        if self.fail_on == "get_object":
            raise RuntimeError("R2 timeout")
        item = self.objects.get((Bucket, Key))
        if item is None:
            raise _FakeClientError("NoSuchKey", 404)
        return {"Body": _FakeS3Body(item["Body"])}

    def head_object(self, *, Bucket: str, Key: str):
        if self.fail_on == "head_object":
            raise RuntimeError("R2 timeout")
        if (Bucket, Key) not in self.objects:
            raise _FakeClientError("404", 404)
        return {"ContentLength": len(self.objects[(Bucket, Key)]["Body"])}

    def list_objects_v2(self, *, Bucket: str, Prefix: str, ContinuationToken=None):
        if self.fail_on == "list_objects_v2":
            raise RuntimeError("R2 list failure")
        matching = sorted(
            key
            for (b, key) in self.objects
            if b == Bucket and key.startswith(Prefix)
        )
        start = int(ContinuationToken) if ContinuationToken is not None else 0
        page_size = 1000 if len(matching) > 1000 else 1
        end = start + page_size
        is_truncated = end < len(matching)
        resp = {
            "Contents": [{"Key": k} for k in matching[start:end]],
            "IsTruncated": is_truncated,
        }
        if is_truncated:
            resp["NextContinuationToken"] = str(end)
        return resp


class TestR2PhotoStorageUnit(unittest.TestCase):
    def test_key_builder_rejects_invalid_ids(self):
        self.assertEqual(
            build_student_photo_key(3, 42),
            "institutes/3/students/42/image_1.jpg",
        )
        for bad in (0, -1, True):
            with self.assertRaises(ValueError):
                build_student_photo_key(bad, 1)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                build_student_photo_key(1, bad)  # type: ignore[arg-type]

    def test_local_storage_upload_retrieve_and_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = LocalEnrollmentPhotoStorage(root_dir=root)
            data = _make_jpeg_bytes()

            self.assertFalse(storage.has_student_photo(1, 10))
            self.assertIsNone(storage.get_student_photo(1, 10))

            filename = storage.put_student_photo(1, 10, data)
            self.assertEqual(filename, "image_1.jpg")
            self.assertTrue((root / "student_10" / "image_1.jpg").is_file())
            self.assertTrue(storage.has_student_photo(1, 10))
            self.assertEqual(storage.list_student_ids_with_photos(1, [10, 11]), {10})

            stored = storage.get_student_photo(1, 10)
            self.assertIsNotNone(stored)
            assert stored is not None
            self.assertEqual(stored.data, data)
            self.assertEqual(stored.media_type, "image/jpeg")

    def test_r2_storage_upload_retrieve_exists_and_missing(self):
        client = _FakeS3Client()
        storage = S3CompatiblePhotoStorage(
            bucket="fa-photos",
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            access_key_id="key-id",
            secret_access_key="secret-key",
            region="auto",
            s3_client=client,
        )
        data = _make_jpeg_bytes()

        self.assertFalse(storage.has_student_photo(1, 5))
        self.assertIsNone(storage.get_student_photo(1, 5))

        storage.put_student_photo(1, 5, data)
        storage.put_student_photo(1, 6, data)
        storage.put_student_photo(2, 5, data)

        self.assertIn(("fa-photos", "institutes/1/students/5/image_1.jpg"), client.objects)
        self.assertIn(("fa-photos", "institutes/2/students/5/image_1.jpg"), client.objects)
        self.assertTrue(storage.has_student_photo(1, 5))
        self.assertEqual(storage.list_student_ids_with_photos(1, [5, 6, 7]), {5, 6})
        self.assertEqual(storage.list_student_ids_with_photos(2, [5, 6]), {5})

        stored = storage.get_student_photo(1, 5)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.data, data)
        self.assertEqual(stored.media_type, "image/jpeg")
        self.assertFalse(client.presign_called)

    def test_r2_pagination_over_1000_objects_and_prefix_isolation(self):
        client = _FakeS3Client()
        storage = S3CompatiblePhotoStorage(
            bucket="fa-photos",
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            access_key_id="key-id",
            secret_access_key="secret-key",
            region="auto",
            s3_client=client,
        )
        for sid in range(1, 1251):
            client.objects[("fa-photos", f"institutes/1/students/{sid}/image_1.jpg")] = {
                "Body": b"x",
                "ContentType": "image/jpeg",
            }
        # Another institute with overlapping prefix digits (10 vs 1)
        client.objects[("fa-photos", "institutes/10/students/1/image_1.jpg")] = {
            "Body": b"x",
            "ContentType": "image/jpeg",
        }
        client.objects[("fa-photos", "institutes/10/students/1251/image_1.jpg")] = {
            "Body": b"x",
            "ContentType": "image/jpeg",
        }

        found_inst1 = storage.list_student_ids_with_photos(1, [1, 500, 1000, 1001, 1250, 1251])
        self.assertEqual(found_inst1, {1, 500, 1000, 1001, 1250})

        found_inst10 = storage.list_student_ids_with_photos(10, [1, 1250, 1251])
        self.assertEqual(found_inst10, {1, 1251})

    def test_r2_configuration_and_backend_errors(self):
        with patch.dict(
            os.environ,
            {
                "STORAGE_BACKEND": "r2",
                "S3_BUCKET": "",
                "S3_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
                "S3_ACCESS_KEY_ID": "k",
                "S3_SECRET_ACCESS_KEY": "s",
            },
        ):
            with self.assertRaises(StorageConfigurationError):
                get_enrollment_photo_storage()

        with self.assertRaises(StorageConfigurationError):
            S3CompatiblePhotoStorage(
                bucket="fa-photos",
                endpoint_url="http://insecure.r2.example.com",
                access_key_id="k",
                secret_access_key="s",
                s3_client=_FakeS3Client(),
            )

        with patch("app.core.storage.ENVIRONMENT", "production"), patch.dict(
            os.environ,
            {
                "STORAGE_BACKEND": "local",
                "REQUIRE_OBJECT_STORAGE": "true",
            },
        ):
            with self.assertRaises(StorageConfigurationError):
                get_enrollment_photo_storage()

        failing = _FakeS3Client()
        failing.fail_on = "put_object"
        storage = S3CompatiblePhotoStorage(
            bucket="fa-photos",
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            access_key_id="k",
            secret_access_key="s",
            s3_client=failing,
        )
        with self.assertRaises(StorageBackendError):
            storage.put_student_photo(1, 1, b"abc")


class TestR2PhotoStorageAPI(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = SessionLocal()

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        app.main.app.dependency_overrides[get_db] = override_get_db

        inst1 = Institute(
            name="Inst One",
            slug="inst-one",
            email="inst1@example.com",
            status="APPROVED",
        )
        inst2 = Institute(
            name="Inst Two",
            slug="inst-two",
            email="inst2@example.com",
            status="APPROVED",
        )
        self.db.add_all([inst1, inst2])
        self.db.flush()

        c1 = Classroom(name="Class 10", institute_id=inst1.id)
        c2 = Classroom(name="Class 10", institute_id=inst2.id)
        self.db.add_all([c1, c2])
        self.db.flush()

        s1 = Section(name="A", class_id=c1.id, institute_id=inst1.id)
        s2 = Section(name="A", class_id=c2.id, institute_id=inst2.id)
        self.db.add_all([s1, s2])
        self.db.flush()

        self.stu1 = Student(
            name="Aarav",
            roll_number="R-1",
            class_id=c1.id,
            section_id=s1.id,
            institute_id=inst1.id,
            status="ACTIVE",
        )
        self.stu2 = Student(
            name="Diya",
            roll_number="R-2",
            class_id=c2.id,
            section_id=s2.id,
            institute_id=inst2.id,
            status="ACTIVE",
        )
        self.db.add_all([self.stu1, self.stu2])
        self.db.flush()

        u1 = User(
            name="Admin One",
            email="admin1@example.com",
            password_hash=hash_password("AdminPass123!"),
            is_active=True,
            is_platform_super_admin=False,
        )
        u2 = User(
            name="Admin Two",
            email="admin2@example.com",
            password_hash=hash_password("AdminPass123!"),
            is_active=True,
            is_platform_super_admin=False,
        )
        self.db.add_all([u1, u2])
        self.db.flush()

        self.db.add_all(
            [
                InstituteMembership(
                    user_id=u1.id,
                    institute_id=inst1.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                ),
                InstituteMembership(
                    user_id=u2.id,
                    institute_id=inst2.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                ),
            ]
        )
        self.db.commit()

        self.inst1_id = inst1.id
        self.token1 = create_access_token(
            subject=str(u1.id),
            token_version=u1.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=inst1.id,
        )
        self.token2 = create_access_token(
            subject=str(u2.id),
            token_version=u2.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=inst2.id,
        )

        self.fake_s3 = _FakeS3Client()
        self.r2_storage = S3CompatiblePhotoStorage(
            bucket="fa-photos",
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            access_key_id="k",
            secret_access_key="s",
            s3_client=self.fake_s3,
        )

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def test_api_upload_list_retrieve_and_tenant_isolation_with_r2(self):
        jpeg = _make_jpeg_bytes()
        body, ctype = _build_multipart("file", "photo.jpg", jpeg, "image/jpeg")

        with (
            patch(
                "app.api.face_registration.get_enrollment_photo_storage",
                return_value=self.r2_storage,
            ),
            patch(
                "app.api.students.get_enrollment_photo_storage",
                return_value=self.r2_storage,
            ),
        ):
            up_st, _, _ = _asgi_request(
                "POST",
                f"/api/v1/face/student/{self.stu1.id}/photo",
                token=self.token1,
                body=body,
                content_type=ctype,
            )
            self.assertEqual(up_st, 200)
            expected_key = f"institutes/{self.inst1_id}/students/{self.stu1.id}/image_1.jpg"
            self.assertIn(("fa-photos", expected_key), self.fake_s3.objects)

            lst_st, _, lst_raw = _asgi_request(
                "GET", "/api/v1/students", token=self.token1
            )
            self.assertEqual(lst_st, 200)
            self.assertTrue(json.loads(lst_raw)[0]["has_face_photo"])

            got_st, got_hdrs, _ = _asgi_request(
                "GET",
                f"/api/v1/students/{self.stu1.id}/face-photo",
                token=self.token1,
            )
            self.assertEqual(got_st, 200)
            self.assertEqual(got_hdrs["content-type"], "image/jpeg")
            self.assertFalse(self.fake_s3.presign_called)

            # Cross-institute admin cannot retrieve or upload stu1 photo
            cross_get, _, _ = _asgi_request(
                "GET",
                f"/api/v1/students/{self.stu1.id}/face-photo",
                token=self.token2,
            )
            self.assertEqual(cross_get, 404)

            cross_up, _, _ = _asgi_request(
                "POST",
                f"/api/v1/face/student/{self.stu1.id}/photo",
                token=self.token2,
                body=body,
                content_type=ctype,
            )
            self.assertEqual(cross_up, 404)

            # Missing photo returns 404
            missing_st, _, _ = _asgi_request(
                "GET",
                f"/api/v1/students/{self.stu2.id}/face-photo",
                token=self.token2,
            )
            self.assertEqual(missing_st, 404)

            # R2 backend failure returns 503 without leaking credentials
            self.fake_s3.fail_on = "get_object"
            err_st, _, err_raw = _asgi_request(
                "GET",
                f"/api/v1/students/{self.stu1.id}/face-photo",
                token=self.token1,
            )
            self.assertEqual(err_st, 503)
            self.assertNotIn(b"secret", err_raw.lower())


if __name__ == "__main__":
    unittest.main()
