import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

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


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.main  # noqa: E402
from app.api.device_auth import reset_device_auth_rate_limiter  # noqa: E402
from app.api.device_sync import reset_device_sync_rate_limiter  # noqa: E402
from app.core.tokens import generate_secure_token  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.models.attendance import Attendance  # noqa: E402
from app.models.classroom import Classroom  # noqa: E402
from app.models.device import Device  # noqa: E402
from app.models.institute import Institute  # noqa: E402
from app.models.section import Section  # noqa: E402
from app.models.student import Student  # noqa: E402
from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402


class _ASGIResponse:
    def __init__(self, status_code: int, body_bytes: bytes) -> None:
        self.status_code = status_code
        self.content = body_bytes
        self.text = body_bytes.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class _ASGIRequestsTransport:
    """In-process ASGI transport connecting desktop services to the real FastAPI app."""

    def request(self, method: str, url: str, **kwargs) -> _ASGIResponse:
        parsed = urlsplit(url)
        query_params = kwargs.get("params") or {}
        query_str = urlencode(query_params, doseq=True) if query_params else parsed.query
        req_headers = [
            (k.lower().encode("utf-8"), str(v).encode("utf-8"))
            for k, v in (kwargs.get("headers") or {}).items()
        ]
        body = b""
        if kwargs.get("json") is not None:
            body = json.dumps(kwargs["json"]).encode("utf-8")
            req_headers.append((b"content-type", b"application/json"))

        async def _call():
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method.upper(),
                "scheme": "http",
                "path": parsed.path,
                "raw_path": parsed.path.encode("utf-8"),
                "query_string": query_str.encode("utf-8"),
                "headers": req_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            }
            sent = False
            status_code = None
            resp_body = bytearray()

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
                    resp_body.extend(message.get("body", b""))

            await app.main.app(scope, receive, send)
            return _ASGIResponse(status_code, bytes(resp_body))

        return asyncio.run(_call())


class _MemoryCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}
        self._db_keys: dict[str, bytes] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._secrets[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._secrets.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._secrets.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        k = _account_key(institute_slug, device_identifier, "db_key")
        if k not in self._db_keys:
            self._db_keys[k] = os.urandom(32)
        return self._db_keys[k]

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        return self._db_keys.get(_account_key(institute_slug, device_identifier, "db_key"))

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._db_keys.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class PhaseE5382CrashBeforeAckBackendE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()

        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        self.backend_db = self.SessionLocal()

        inst = Institute(
            name="Crash Ack Inst",
            slug="crash-ack-inst",
            email="crash@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.backend_db.add(inst)
        self.backend_db.flush()

        cls = Classroom(institute_id=inst.id, name="10")
        self.backend_db.add(cls)
        self.backend_db.flush()
        sec = Section(institute_id=inst.id, class_id=cls.id, name="A")
        self.backend_db.add(sec)
        self.backend_db.flush()
        self.student = Student(
            institute_id=inst.id,
            roll_number="CA-1",
            name="Crash Student",
            class_id=cls.id,
            section_id=sec.id,
            status="ACTIVE",
        )
        self.backend_db.add(self.student)

        self.secret, sec_hash = generate_secure_token()
        self.device = Device(
            institute_id=inst.id,
            device_name="Crash Gate",
            device_identifier="CRASH-GATE-1",
            credential_hash=sec_hash,
            credential_version=1,
            status="ACTIVE",
        )
        self.backend_db.add(self.device)
        self.backend_db.commit()
        self.backend_db.refresh(self.student)
        self.backend_db.refresh(self.device)
        self.inst = inst

        self.tmp_dir = tempfile.TemporaryDirectory()
        self.local_db_path = Path(self.tmp_dir.name) / "desktop_crash_ack.db"
        self.cred_store = _MemoryCredentialStore()
        self.db_key = self.cred_store.get_or_create_db_key("_local_db", "encryption_key")
        self.cred_store.set_device_secret("crash-ack-inst", "CRASH-GATE-1", self.secret)
        self.transport = _ASGIRequestsTransport()

    def tearDown(self) -> None:
        self.backend_db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()
        self.tmp_dir.cleanup()
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()

    def _build_desktop_sync(self):
        local_db = LocalDatabase(db_path=self.local_db_path, encryption_key=self.db_key)
        local_db.initialize()
        if local_db.load_device_config() is None:
            local_db.save_device_config(
                institute_slug="crash-ack-inst",
                institute_id=self.inst.id,
                device_id=self.device.id,
                device_identifier="CRASH-GATE-1",
                device_name="Crash Gate",
                timezone_name="UTC",
                model_version="dlib-128d",
                device_status="ACTIVE",
            )
        auth = DeviceAuthService(
            local_db=local_db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=self.transport,
        )
        att_sync = AttendanceSyncService(
            local_db=local_db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=self.transport,
        )
        return local_db, att_sync

    def test_crash_before_local_ack_retries_same_client_event_id_idempotently(self):
        # 1. Enqueue pending attendance event
        db1, sync1 = self._build_desktop_sync()
        client_event_id = db1.enqueue_attendance(
            student_id=self.student.id,
            device_event_time_utc=datetime.now(timezone.utc).isoformat(),
            confidence_score=0.95,
        )

        # 2-4. Submit to real backend, let backend commit, crash before local SYNCED ack
        with patch.object(
            db1,
            "mark_attendance_synced",
            side_effect=RuntimeError("Simulated abrupt crash before local ACK"),
        ):
            with self.assertRaises(RuntimeError):
                sync1.sync_pending_attendance()

        # Verify backend actually committed the attendance row once
        self.backend_db.expire_all()
        rows_after_crash = (
            self.backend_db.query(Attendance)
            .filter(Attendance.client_event_id == client_event_id)
            .all()
        )
        self.assertEqual(len(rows_after_crash), 1)

        # 5-6. Reinitialize desktop services and verify event is still PENDING with same client_event_id
        db2, sync2 = self._build_desktop_sync()
        pending = db2.get_pending_attendance()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["client_event_id"], client_event_id)

        # 7-9. Retry synchronization with exact same client_event_id -> backend idempotency prevents duplicate
        res = sync2.sync_pending_attendance()
        self.assertEqual(res["synced"], 1)
        self.assertEqual(db2.get_pending_attendance(), [])
        self.assertEqual(sync2.get_attendance_sync_status()["synced"], 1)

        self.backend_db.expire_all()
        all_rows = (
            self.backend_db.query(Attendance)
            .filter(Attendance.student_id == self.student.id)
            .all()
        )
        self.assertEqual(len(all_rows), 1)
        self.assertEqual(all_rows[0].client_event_id, client_event_id)


if __name__ == "__main__":
    unittest.main()
