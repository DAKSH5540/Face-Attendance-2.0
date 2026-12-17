import asyncio
import json
import logging
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlsplit

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
DESKTOP_SITE_PACKAGES = DESKTOP_DIR / "venv" / "lib" / "python3.9" / "site-packages"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))
if DESKTOP_SITE_PACKAGES.exists() and str(DESKTOP_SITE_PACKAGES) not in sys.path:
    sys.path.append(str(DESKTOP_SITE_PACKAGES))

import app.main  # noqa: E402
from app.api.device_auth import reset_device_auth_rate_limiter  # noqa: E402
from app.api.device_sync import reset_device_sync_rate_limiter  # noqa: E402
from app.api.devices import reset_enroll_rate_limiter  # noqa: E402
from app.core.auth import create_device_access_token  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.models.attendance import Attendance  # noqa: E402
from app.models.device import Device  # noqa: E402
from app.models.institute import Institute  # noqa: E402
from app.models.institute_membership import InstituteMembership  # noqa: E402
from app.models.user import User  # noqa: E402
from core.session import Session as HumanSession  # noqa: E402
from services.attendance_sync_service import (  # noqa: E402
    AttendanceAuthenticationError,
    AttendanceSyncService,
)
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import (  # noqa: E402
    DeviceAccessDeniedError,
    DeviceAuthService,
    DeviceInvalidCredentialsError,
)
from services.device_enrollment_service import DeviceEnrollmentService  # noqa: E402
from services.embedding_sync_service import (  # noqa: E402
    EmbeddingSyncService,
    SyncInstituteMismatchError,
    SyncInvalidResponseError,
    SyncNetworkError,
)
from services.local_db import LocalDatabase  # noqa: E402


class MockCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._store[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._store.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        key = self.get_db_key(institute_slug, device_identifier)
        if key is None:
            raw = os.urandom(32)
            self._store[_account_key(institute_slug, device_identifier, "db_key")] = raw.hex()
            return raw
        return key

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        val = self._store.get(_account_key(institute_slug, device_identifier, "db_key"))
        return bytes.fromhex(val) if val is not None else None

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class AsgiResponse:
    def __init__(self, status_code: int, body_bytes: bytes) -> None:
        self.status_code = status_code
        self._body_bytes = body_bytes

    def json(self) -> Any:
        text_val = self._body_bytes.decode("utf-8")
        return json.loads(text_val) if text_val else None


class AsgiHttpTransport:
    """In-process ASGI transport routing desktop HTTP requests directly to FastAPI."""

    def __init__(
        self,
        *,
        interceptor: Optional[Callable[[str, str, Optional[dict[str, Any]]], Optional[Exception]]] = None,
    ) -> None:
        self.interceptor = interceptor
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> AsgiResponse:
        self.calls.append({"method": method, "url": url, "params": params})
        if self.interceptor is not None:
            exc = self.interceptor(method, url, params)
            if exc is not None:
                raise exc

        parsed = urlsplit(url)
        path = parsed.path
        query_items: list[tuple[str, str]] = []
        if parsed.query:
            query_items.append((parsed.query, ""))
        query_string = urlencode(
            {k: v for k, v in (params or {}).items() if v is not None},
            doseq=True,
        )
        if parsed.query and query_string:
            query_string = f"{parsed.query}&{query_string}"
        elif parsed.query:
            query_string = parsed.query

        raw_headers: list[tuple[bytes, bytes]] = []
        for k, v in (headers or {}).items():
            raw_headers.append((k.lower().encode("utf-8"), v.encode("utf-8")))

        body = b""
        if json is not None:
            body = __import__("json").dumps(json).encode("utf-8")
            raw_headers.append((b"content-type", b"application/json"))

        async def _call() -> AsgiResponse:
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method.upper(),
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("utf-8"),
                "query_string": query_string.encode("utf-8"),
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            }
            sent = False
            status_code = 500
            chunks = bytearray()

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                elif message["type"] == "http.response.body":
                    chunks.extend(message.get("body", b""))

            await app.main.app(scope, receive, send)
            return AsgiResponse(status_code=status_code, body_bytes=bytes(chunks))

        return asyncio.run(_call())


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class TestPhaseE52b3DesktopBackendE2EPG(unittest.TestCase):
    BASE_URL = "http://testserver/api/v1"

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping Phase E.5.2b.3 PostgreSQL E2E tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e2e_dev_{uuid.uuid4().hex[:8]}"
        cls.admin_engine = create_engine(cls.pg_url)
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.test_schema}"'))

        cls.engine = create_engine(
            cls.pg_url,
            connect_args={"options": f"-csearch_path={cls.test_schema}"},
        )
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(cls.engine)

        # Verify Migration 4 tables, columns, and constraints exist in the isolated schema
        with cls.engine.connect() as conn:
            has_enrollments = conn.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = :schema AND table_name = 'device_enrollments'
                    )
                    """
                ),
                {"schema": cls.test_schema},
            ).scalar_one()
            if not has_enrollments:
                raise RuntimeError("device_enrollments table missing in test schema")

            has_watermark = conn.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = :schema
                          AND table_name = 'institutes'
                          AND column_name = 'embedding_retention_watermark'
                    )
                    """
                ),
                {"schema": cls.test_schema},
            ).scalar_one()
            if not has_watermark:
                raise RuntimeError("institutes.embedding_retention_watermark missing in test schema")

            has_cred_ver = conn.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = :schema
                          AND table_name = 'devices'
                          AND column_name = 'credential_version'
                    )
                    """
                ),
                {"schema": cls.test_schema},
            ).scalar_one()
            if not has_cred_ver:
                raise RuntimeError("devices.credential_version missing in test schema")

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

    @classmethod
    def tearDownClass(cls):
        app.main.app.dependency_overrides.clear()
        if hasattr(cls, "engine"):
            Base.metadata.drop_all(cls.engine)
            cls.engine.dispose()
        if hasattr(cls, "admin_engine"):
            with cls.admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{cls.test_schema}" RESTRICT'))
                leftover = conn.execute(
                    text(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM information_schema.schemata
                            WHERE schema_name = :schema
                        )
                        """
                    ),
                    {"schema": cls.test_schema},
                ).scalar_one()
                if leftover:
                    raise RuntimeError(f"Test schema {cls.test_schema} was not cleaned up!")
            cls.admin_engine.dispose()

    def setUp(self):
        HumanSession.clear()
        reset_enroll_rate_limiter()
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.transport = AsgiHttpTransport()
        self.cred_store = MockCredentialStore()

    def tearDown(self):
        HumanSession.clear()
        self.tmpdir.cleanup()

    def _new_local_db(self, slug: str, device_identifier: str) -> LocalDatabase:
        db_path = Path(self.tmpdir.name) / f"{slug}_{device_identifier}.db"
        key = self.cred_store.get_or_create_db_key(slug, device_identifier)
        local_db = LocalDatabase(db_path=db_path, encryption_key=key)
        local_db.initialize()
        return local_db

    def _seed_institute_and_admin(self, suffix: str) -> dict[str, Any]:
        slug = f"inst-{suffix}-{uuid.uuid4().hex[:6]}"
        email = f"admin-{suffix}-{uuid.uuid4().hex[:6]}@example.com"
        password = "AdminPassword!123"
        db = self.SessionLocal()
        try:
            inst = Institute(
                name=f"Institute {suffix}",
                slug=slug,
                email=f"contact-{slug}@example.com",
                timezone="Asia/Kolkata",
                status="APPROVED",
            )
            db.add(inst)
            db.flush()

            user = User(
                name=f"Admin {suffix}",
                email=email,
                password_hash=hash_password(password),
                is_platform_super_admin=False,
                is_active=True,
                requires_email_verification=False,
                email_verified_at=datetime.now(timezone.utc),
                token_version=1,
            )
            db.add(user)
            db.flush()

            membership = InstituteMembership(
                institute_id=inst.id,
                user_id=user.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
            db.add(membership)
            db.commit()
            institute_id = inst.id
            user_id = user.id
        finally:
            db.close()

        login_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/auth/login",
            json={"email": email, "password": password},
        )
        self.assertEqual(login_resp.status_code, 200, login_resp.json())
        admin_token = login_resp.json()["access_token"]
        return {
            "institute_id": institute_id,
            "institute_slug": slug,
            "user_id": user_id,
            "admin_token": admin_token,
        }

    def _enroll_and_activate_device(
        self,
        *,
        institute_slug: str,
        admin_token: str,
        device_identifier: str,
        device_name: str,
    ) -> dict[str, Any]:
        local_db = self._new_local_db(institute_slug, device_identifier)
        enroll_svc = DeviceEnrollmentService(
            local_db=local_db,
            credential_store=self.cred_store,
            base_url=self.BASE_URL,
            transport=self.transport,
        )

        # Admin creates enrollment code
        code_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/enrollments",
            json={"device_name_hint": device_name, "expires_in_minutes": 15},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(code_resp.status_code, 201, code_resp.json())
        enrollment_code = code_resp.json()["enrollment_code"]

        # Desktop enrolls device
        enrolled = enroll_svc.enroll(
            institute_slug=institute_slug,
            enrollment_code=enrollment_code,
            device_identifier=device_identifier,
            device_name=device_name,
        )
        self.assertEqual(enrolled["device_status"], "PENDING")
        self.assertNotIn("device_secret", enrolled)

        # Admin approves device -> receives one-time secret
        approve_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/{enrolled['device_id']}/approve",
            json={"reason": "E2E approval"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(approve_resp.status_code, 200, approve_resp.json())
        device_secret = approve_resp.json()["device_secret"]

        enroll_svc.store_provisioned_secret(
            institute_slug=institute_slug,
            device_identifier=device_identifier,
            device_secret=device_secret,
        )

        auth_svc = DeviceAuthService(
            local_db=local_db,
            credential_store=self.cred_store,
            base_url=self.BASE_URL,
            transport=self.transport,
        )
        return {
            "local_db": local_db,
            "enroll_svc": enroll_svc,
            "auth_svc": auth_svc,
            "device_id": enrolled["device_id"],
            "device_secret": device_secret,
        }

    def _create_class_section_student(
        self,
        *,
        admin_token: str,
        class_name: str,
        section_name: str,
        roll_number: str,
        student_name: str,
        embedding_vec: list[float],
    ) -> int:
        headers = {"Authorization": f"Bearer {admin_token}"}
        cls_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/classes",
            json={"name": class_name},
            headers=headers,
        )
        if cls_resp.status_code == 201:
            class_id = cls_resp.json()["id"]
        else:
            list_cls = self.transport.request("GET", f"{self.BASE_URL}/classes", headers=headers).json()
            class_id = next(c["id"] for c in list_cls if c["name"] == class_name)

        sec_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/sections",
            json={"name": section_name, "class_id": class_id},
            headers=headers,
        )
        if sec_resp.status_code == 201:
            section_id = sec_resp.json()["id"]
        else:
            list_sec = self.transport.request("GET", f"{self.BASE_URL}/sections", headers=headers).json()
            section_id = next(
                s["id"] for s in list_sec if s["name"] == section_name and s["class_id"] == class_id
            )

        stu_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/students",
            json={
                "name": student_name,
                "roll_number": roll_number,
                "class_id": class_id,
                "section_id": section_id,
            },
            headers=headers,
        )
        self.assertEqual(stu_resp.status_code, 201, stu_resp.json())
        student_id = stu_resp.json()["id"]

        face_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/face/register",
            json={"student_id": student_id, "embedding": json.dumps(embedding_vec), "image_count": 5},
            headers=headers,
        )
        self.assertEqual(face_resp.status_code, 200, face_resp.json())
        return student_id

    def _emb_vec(self, base: float) -> list[float]:
        return [round(base + i * 0.001, 4) for i in range(128)]

    def test_01_enrollment_auth_and_device_me_e2e(self):
        inst = self._seed_institute_and_admin("e2e1")
        ctx = self._enroll_and_activate_device(
            institute_slug=inst["institute_slug"],
            admin_token=inst["admin_token"],
            device_identifier="gate-01",
            device_name="Gate Camera 01",
        )
        local_db: LocalDatabase = ctx["local_db"]
        auth_svc: DeviceAuthService = ctx["auth_svc"]

        token = auth_svc.get_valid_token()
        self.assertTrue(token)

        me = auth_svc.verify_device_session()
        self.assertEqual(me["device_id"], ctx["device_id"])
        self.assertEqual(me["institute_id"], inst["institute_id"])
        self.assertEqual(me["device_identifier"], "gate-01")
        self.assertEqual(me["status"], "ACTIVE")

        cfg = local_db.load_device_config()
        self.assertEqual(cfg["device_status"], "ACTIVE")

    def test_02_embedding_sync_snapshot_incremental_deactivation_and_resync_e2e(self):
        inst = self._seed_institute_and_admin("e2e2")
        ctx = self._enroll_and_activate_device(
            institute_slug=inst["institute_slug"],
            admin_token=inst["admin_token"],
            device_identifier="sync-cam-01",
            device_name="Sync Camera 01",
        )
        local_db: LocalDatabase = ctx["local_db"]
        auth_svc: DeviceAuthService = ctx["auth_svc"]
        sync_svc = EmbeddingSyncService(
            local_db=local_db,
            auth_service=auth_svc,
            base_url=self.BASE_URL,
            transport=self.transport,
            page_limit=2,  # forces multi-page snapshot for 3 students
        )

        v1 = self._emb_vec(0.1)
        v2 = self._emb_vec(0.2)
        v3 = self._emb_vec(0.3)
        s1 = self._create_class_section_student(
            admin_token=inst["admin_token"],
            class_name="Class 10",
            section_name="A",
            roll_number="R001",
            student_name="Alice",
            embedding_vec=v1,
        )
        s2 = self._create_class_section_student(
            admin_token=inst["admin_token"],
            class_name="Class 10",
            section_name="A",
            roll_number="R002",
            student_name="Bob",
            embedding_vec=v2,
        )
        s3 = self._create_class_section_student(
            admin_token=inst["admin_token"],
            class_name="Class 10",
            section_name="A",
            roll_number="R003",
            student_name="Charlie",
            embedding_vec=v3,
        )

        # Multi-page full snapshot
        snap_res = sync_svc.sync_full_snapshot()
        self.assertEqual(snap_res["staged_count"], 3)
        self.assertEqual(snap_res["pages_fetched"], 2)

        active = {r["student_id"]: r for r in local_db.read_active_embeddings("dlib-128d")}
        self.assertEqual(set(active.keys()), {s1, s2, s3})
        self.assertEqual(json.loads(active[s1]["embedding"]), v1)
        self.assertEqual(json.loads(active[s2]["embedding"]), v2)
        self.assertEqual(json.loads(active[s3]["embedding"]), v3)

        # Verify SQLite stores encrypted ciphertext (not plaintext)
        conn = sqlite3.connect(local_db.db_path)
        try:
            raw_blob = conn.execute(
                "SELECT encrypted_embedding FROM active_embeddings WHERE student_id = ?",
                (s1,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn(b"0.101", raw_blob)

        # Add 4th student after snapshot -> incremental UPSERT
        v4 = self._emb_vec(0.4)
        s4 = self._create_class_section_student(
            admin_token=inst["admin_token"],
            class_name="Class 10",
            section_name="A",
            roll_number="R004",
            student_name="Diana",
            embedding_vec=v4,
        )
        inc_up = sync_svc.sync_incremental()
        self.assertEqual(inc_up["changes_applied"], 1)
        active = {r["student_id"]: r for r in local_db.read_active_embeddings("dlib-128d")}
        self.assertEqual(set(active.keys()), {s1, s2, s3, s4})
        self.assertEqual(json.loads(active[s4]["embedding"]), v4)

        # Deactivate student s2 via backend -> incremental DELETE tombstone
        del_resp = self.transport.request(
            "DELETE",
            f"{self.BASE_URL}/students/{s2}",
            headers={"Authorization": f"Bearer {inst['admin_token']}"},
        )
        self.assertEqual(del_resp.status_code, 200, del_resp.json())
        inc_del = sync_svc.sync_incremental()
        self.assertEqual(inc_del["changes_applied"], 1)
        active_ids = {r["student_id"] for r in local_db.read_active_embeddings("dlib-128d")}
        self.assertEqual(active_ids, {s1, s3, s4})
        cursor_before_resync = sync_svc.get_sync_status()["last_cursor"]

        # Network failure mid-snapshot preserves active_embeddings and last_cursor
        snap_calls = {"n": 0}

        def fail_page_2(method: str, url: str, params: Optional[dict[str, Any]]):
            if url.endswith("/device/embeddings/snapshot"):
                snap_calls["n"] += 1
                if snap_calls["n"] == 2:
                    return requests.ConnectionError("Mid-snapshot disconnect")
            return None

        self.transport.interceptor = fail_page_2
        with self.assertRaises(SyncNetworkError):
            sync_svc.sync_full_snapshot()
        self.transport.interceptor = None
        self.assertEqual(
            {r["student_id"] for r in local_db.read_active_embeddings("dlib-128d")},
            {s1, s3, s4},
        )
        self.assertEqual(sync_svc.get_sync_status()["last_cursor"], cursor_before_resync)

        # Interrupted snapshot recovery via sync()
        self.assertTrue(sync_svc.get_sync_status()["snapshot_in_progress"])
        recovered = sync_svc.sync()
        self.assertEqual(recovered["mode"], "full_snapshot")
        self.assertFalse(sync_svc.get_sync_status()["snapshot_in_progress"])

        # Force resync_required realistically: set watermark <= snapshot_cursor while local cursor is behind
        db = self.SessionLocal()
        try:
            db.execute(
                text("UPDATE institutes SET embedding_retention_watermark = :wm WHERE id = :id"),
                {"wm": recovered["last_cursor"], "id": inst["institute_id"]},
            )
            db.commit()
        finally:
            db.close()
        local_db.save_sync_cursor("dlib-128d", max(0, recovered["last_cursor"] - 1))

        resync_res = sync_svc.sync()
        self.assertEqual(resync_res["mode"], "full_snapshot")

        # Unsupported model version rejected by backend
        with self.assertRaises(SyncInvalidResponseError):
            sync_svc.sync_full_snapshot(model_version="unsupported-v99")

        # Institute mismatch rejected locally
        local_db.save_device_config(
            institute_slug=inst["institute_slug"],
            institute_id=inst["institute_id"] + 999,
            device_id=ctx["device_id"],
            device_identifier="sync-cam-01",
            device_name="Sync Camera 01",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        with self.assertRaises(SyncInstituteMismatchError):
            sync_svc.sync_full_snapshot()

    def test_03_offline_attendance_upload_idempotency_rejection_and_timezone_e2e(self):
        inst = self._seed_institute_and_admin("e2e3")
        ctx = self._enroll_and_activate_device(
            institute_slug=inst["institute_slug"],
            admin_token=inst["admin_token"],
            device_identifier="att-cam-01",
            device_name="Attendance Camera 01",
        )
        local_db: LocalDatabase = ctx["local_db"]
        auth_svc: DeviceAuthService = ctx["auth_svc"]
        att_svc = AttendanceSyncService(
            local_db=local_db,
            auth_service=auth_svc,
            base_url=self.BASE_URL,
            transport=self.transport,
        )

        s1 = self._create_class_section_student(
            admin_token=inst["admin_token"],
            class_name="Class 11",
            section_name="B",
            roll_number="R101",
            student_name="Eve",
            embedding_vec=self._emb_vec(0.15),
        )

        # 2026-12-10T19:00:00+00:00 in Asia/Kolkata (+05:30) -> 2026-12-11 00:30:00 IST -> date 2026-12-11!
        tz_event_time = "2026-12-10T19:00:00+00:00"
        c_valid = local_db.enqueue_attendance(
            student_id=s1,
            device_event_time_utc=tz_event_time,
            confidence_score=0.94,
        )
        c_invalid = local_db.enqueue_attendance(
            student_id=999999,  # non-existent student -> TERMINAL_REJECTED
            device_event_time_utc=tz_event_time,
            confidence_score=0.88,
        )
        self.assertEqual(att_svc.get_attendance_sync_status()["pending"], 2)

        upload_res = att_svc.sync_pending_attendance()
        self.assertEqual(upload_res["received"], 2)
        self.assertEqual(upload_res["synced"], 1)
        self.assertEqual(upload_res["terminal_rejected"], 1)
        self.assertEqual(upload_res["still_pending"], 0)

        # Verify backend PostgreSQL Attendance row & Asia/Kolkata date
        db = self.SessionLocal()
        try:
            att_rows = (
                db.query(Attendance)
                .filter(Attendance.institute_id == inst["institute_id"], Attendance.student_id == s1)
                .all()
            )
            self.assertEqual(len(att_rows), 1)
            self.assertEqual(str(att_rows[0].attendance_date), "2026-12-11")
            self.assertEqual(att_rows[0].client_event_id, c_valid)
        finally:
            db.close()

        # Verify SQLite preserves SYNCED and TERMINAL_REJECTED history
        conn = sqlite3.connect(local_db.db_path)
        conn.row_factory = sqlite3.Row
        try:
            r_valid = dict(
                conn.execute("SELECT * FROM attendance_queue WHERE client_event_id = ?", (c_valid,)).fetchone()
            )
            r_invalid = dict(
                conn.execute("SELECT * FROM attendance_queue WHERE client_event_id = ?", (c_invalid,)).fetchone()
            )
        finally:
            conn.close()
        self.assertEqual(r_valid["sync_status"], "SYNCED")
        self.assertEqual(r_valid["server_outcome"], "CREATED")
        self.assertEqual(r_invalid["sync_status"], "TERMINAL_REJECTED")
        self.assertIn("INVALID_STUDENT", r_invalid["server_outcome"])

        # Idempotency retry with the exact same client_event_id
        conn = sqlite3.connect(local_db.db_path)
        try:
            conn.execute(
                "UPDATE attendance_queue SET sync_status = 'PENDING', server_outcome = NULL WHERE client_event_id = ?",
                (c_valid,),
            )
            conn.commit()
        finally:
            conn.close()

        retry_res = att_svc.sync_pending_attendance()
        self.assertEqual(retry_res["synced"], 1)
        conn = sqlite3.connect(local_db.db_path)
        try:
            outcome = conn.execute(
                "SELECT server_outcome FROM attendance_queue WHERE client_event_id = ?",
                (c_valid,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(outcome, "DUPLICATE_EVENT")

    def test_04_security_isolation_revocation_and_no_secret_leakage(self):
        inst_a = self._seed_institute_and_admin("secA")
        inst_b = self._seed_institute_and_admin("secB")

        ctx_a = self._enroll_and_activate_device(
            institute_slug=inst_a["institute_slug"],
            admin_token=inst_a["admin_token"],
            device_identifier="sec-cam-a",
            device_name="Sec Cam A",
        )
        local_db_a: LocalDatabase = ctx_a["local_db"]
        auth_a: DeviceAuthService = ctx_a["auth_svc"]
        sync_a = EmbeddingSyncService(
            local_db=local_db_a,
            auth_service=auth_a,
            base_url=self.BASE_URL,
            transport=self.transport,
        )
        att_a = AttendanceSyncService(
            local_db=local_db_a,
            auth_service=auth_a,
            base_url=self.BASE_URL,
            transport=self.transport,
        )

        # Create student in Institute B only
        sb = self._create_class_section_student(
            admin_token=inst_b["admin_token"],
            class_name="Class B1",
            section_name="A",
            roll_number="RB01",
            student_name="Other Inst Student",
            embedding_vec=self._emb_vec(0.6),
        )

        # 1. Human JWT cannot authenticate device endpoints
        for path in ("/device/me", "/device/embeddings/snapshot"):
            resp = self.transport.request(
                "GET",
                f"{self.BASE_URL}{path}",
                headers={"Authorization": f"Bearer {inst_a['admin_token']}"},
            )
            self.assertEqual(resp.status_code, 401)

        # 2. Device JWT cannot authenticate human endpoints
        device_jwt = auth_a.get_valid_token()
        for path in ("/students", "/dashboard", "/me"):
            resp = self.transport.request(
                "GET",
                f"{self.BASE_URL}{path}",
                headers={"Authorization": f"Bearer {device_jwt}"},
            )
            self.assertEqual(resp.status_code, 401)

        # 3. Device A cannot read Institute B embeddings
        sync_a.sync_full_snapshot()
        self.assertEqual(local_db_a.read_active_embeddings("dlib-128d"), [])

        # 4. Device A cannot mark attendance for Institute B student
        c_cross = local_db_a.enqueue_attendance(
            student_id=sb,
            device_event_time_utc="2026-12-11T08:00:00+00:00",
        )
        cross_res = att_a.sync_pending_attendance()
        self.assertEqual(cross_res["terminal_rejected"], 1)
        db = self.SessionLocal()
        try:
            self.assertEqual(
                db.query(Attendance).filter(Attendance.institute_id == inst_b["institute_id"]).count(),
                0,
            )
        finally:
            db.close()

        # 5. Expired device JWT is rejected
        expired_jwt = create_device_access_token(
            device_id=ctx_a["device_id"],
            institute_id=inst_a["institute_id"],
            credential_version=1,
            expires_minutes=-1,
        )
        exp_resp = self.transport.request(
            "GET",
            f"{self.BASE_URL}/device/me",
            headers={"Authorization": f"Bearer {expired_jwt}"},
        )
        self.assertEqual(exp_resp.status_code, 401)

        # 6. Credential-version mismatch after rotation rejects old JWT
        old_jwt = auth_a.get_valid_token()
        rot_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/{ctx_a['device_id']}/rotate-secret",
            json={"reason": "Routine rotation"},
            headers={"Authorization": f"Bearer {inst_a['admin_token']}"},
        )
        self.assertEqual(rot_resp.status_code, 200)
        new_secret = rot_resp.json()["device_secret"]
        rot_me = self.transport.request(
            "GET",
            f"{self.BASE_URL}/device/me",
            headers={"Authorization": f"Bearer {old_jwt}"},
        )
        self.assertEqual(rot_me.status_code, 401)

        # Update provisioned secret so device can re-auth cleanly before suspend/revoke tests
        ctx_a["enroll_svc"].store_provisioned_secret(
            institute_slug=inst_a["institute_slug"],
            device_identifier="sec-cam-a",
            device_secret=new_secret,
        )
        auth_a.clear_token()
        fresh_jwt = auth_a.get_valid_token()

        # Enqueue a pending event and verify suspension/revocation/unapproved preserve it
        pending_cid = local_db_a.enqueue_attendance(
            student_id=1,
            device_event_time_utc="2026-12-11T09:00:00+00:00",
        )

        # 7. Suspended device is rejected (403 on /device/me) and preserves queue
        susp_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/{ctx_a['device_id']}/suspend",
            json={"reason": "Suspicious activity"},
            headers={"Authorization": f"Bearer {inst_a['admin_token']}"},
        )
        self.assertEqual(susp_resp.status_code, 200)
        with self.assertRaises(DeviceAccessDeniedError):
            auth_a.verify_device_session()
        self.assertEqual(local_db_a.load_device_config()["device_status"], "SUSPENDED")
        self.assertEqual(
            [r["client_event_id"] for r in local_db_a.get_pending_attendance()],
            [pending_cid],
        )

        # Reactivate device, then test unapproved/suspended institute
        react_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/{ctx_a['device_id']}/reactivate",
            json={"reason": "Restore before institute suspension test"},
            headers={"Authorization": f"Bearer {inst_a['admin_token']}"},
        )
        self.assertEqual(react_resp.status_code, 200)
        auth_a.clear_token()
        fresh_jwt = auth_a.get_valid_token()

        # 8. Unapproved/suspended institute is rejected
        db = self.SessionLocal()
        try:
            db.execute(
                text("UPDATE institutes SET status = 'SUSPENDED' WHERE id = :id"),
                {"id": inst_a["institute_id"]},
            )
            db.commit()
        finally:
            db.close()

        unapp_resp = self.transport.request(
            "GET",
            f"{self.BASE_URL}/device/me",
            headers={"Authorization": f"Bearer {fresh_jwt}"},
        )
        self.assertEqual(unapp_resp.status_code, 403)
        self.assertEqual(
            [r["client_event_id"] for r in local_db_a.get_pending_attendance()],
            [pending_cid],
        )

        # Restore institute to APPROVED, then revoke device
        db = self.SessionLocal()
        try:
            db.execute(
                text("UPDATE institutes SET status = 'APPROVED' WHERE id = :id"),
                {"id": inst_a["institute_id"]},
            )
            db.commit()
        finally:
            db.close()

        # 9. Revoked device is rejected (401 on token exchange) and preserves queue
        rev_resp = self.transport.request(
            "POST",
            f"{self.BASE_URL}/devices/{ctx_a['device_id']}/revoke",
            json={"reason": "Decommissioned"},
            headers={"Authorization": f"Bearer {inst_a['admin_token']}"},
        )
        self.assertEqual(rev_resp.status_code, 200)
        with self.assertRaises((DeviceInvalidCredentialsError, AttendanceAuthenticationError)):
            att_a.sync_pending_attendance()
        self.assertEqual(
            [r["client_event_id"] for r in local_db_a.get_pending_attendance()],
            [pending_cid],
        )

        # 10. Device secrets & JWTs never appear in SQLite
        conn = sqlite3.connect(local_db_a.db_path)
        try:
            dump = "\n".join(
                repr(conn.execute(f"SELECT * FROM {tbl}").fetchall())
                for tbl in ("device_config", "sync_state", "attendance_queue")
            )
        finally:
            conn.close()
        for sensitive in (ctx_a["device_secret"], new_secret, device_jwt, fresh_jwt):
            self.assertNotIn(sensitive, dump)


if __name__ == "__main__":
    unittest.main()
