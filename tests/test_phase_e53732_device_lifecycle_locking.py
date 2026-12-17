import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import make_url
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
from app.api import devices as devices_api
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.devices import reset_enroll_rate_limiter
from app.core.auth import TOKEN_SCOPE_TENANT, create_access_token
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


def _http_request(
    method: str,
    path: str,
    *,
    token: str = None,
    json_body: dict = None,
):
    headers = []
    body = b""
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.append((b"content-type", b"application/json"))

    async def _call():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": headers,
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
        raw_text = resp_body.decode("utf-8")
        try:
            parsed = json.loads(raw_text) if raw_text else None
        except json.JSONDecodeError:
            parsed = raw_text
        return status_code, parsed

    return asyncio.run(_call())


class PhaseE53732DeviceLifecycleLockingUnitTests(unittest.TestCase):
    """Verify SQLite compatibility and for_update=True usage on lifecycle endpoints."""

    def setUp(self):
        reset_device_auth_rate_limiter()
        reset_enroll_rate_limiter()
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        self.db = self.SessionLocal()
        pw = hash_password("TestPass123!")

        self.inst = Institute(
            name="Lock Unit Inst",
            slug="lock-unit-inst",
            email="lock-unit@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.db.add(self.inst)
        self.db.flush()

        self.admin = User(
            name="Lock Admin",
            email="lock-admin@example.invalid",
            password_hash=pw,
            is_active=True,
            token_version=1,
        )
        self.db.add(self.admin)
        self.db.flush()

        self.db.add(
            InstituteMembership(
                user_id=self.admin.id,
                institute_id=self.inst.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
        )
        self.device = Device(
            institute_id=self.inst.id,
            device_name="Unit Gate",
            device_identifier="UNIT-GATE-1",
            credential_hash=None,
            credential_version=1,
            status="PENDING",
            created_by=self.admin.id,
        )
        self.db.add(self.device)
        self.db.commit()
        self.db.refresh(self.device)

        self.admin_token = create_access_token(
            subject=str(self.admin.id),
            token_version=self.admin.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=self.inst.id,
        )

    def tearDown(self):
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()

    def test_lifecycle_endpoints_request_for_update_and_work_on_sqlite(self):
        calls = []
        orig = devices_api._get_institute_device_or_404

        def spy(db, institute_id, device_id, *, for_update=False):
            calls.append(for_update)
            return orig(db, institute_id, device_id, for_update=for_update)

        with patch.object(devices_api, "_get_institute_device_or_404", side_effect=spy):
            # Read-only get_device uses for_update=False
            st, _ = _http_request(
                "GET", f"/api/v1/devices/{self.device.id}", token=self.admin_token
            )
            self.assertEqual(st, 200)

            # Mutating lifecycle endpoints use for_update=True
            st, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/approve",
                token=self.admin_token,
            )
            self.assertEqual(st, 200)

            st, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/rotate-secret",
                token=self.admin_token,
            )
            self.assertEqual(st, 200)

            st, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/suspend",
                token=self.admin_token,
                json_body={"reason": "unit"},
            )
            self.assertEqual(st, 200)

            st, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/reactivate",
                token=self.admin_token,
            )
            self.assertEqual(st, 200)

            st, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/revoke",
                token=self.admin_token,
                json_body={"reason": "unit"},
            )
            self.assertEqual(st, 200)

            # Revoked device cannot be reactivated or rotated
            st_react, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/reactivate",
                token=self.admin_token,
            )
            self.assertEqual(st_react, 409)
            st_rot, _ = _http_request(
                "POST",
                f"/api/v1/devices/{self.device.id}/rotate-secret",
                token=self.admin_token,
            )
            self.assertEqual(st_rot, 409)

        self.assertEqual(calls, [False, True, True, True, True, True, True, True])


class PhaseE53732DeviceLifecycleLockingPGTests(unittest.TestCase):
    """PostgreSQL-backed row-locking concurrency tests for device lifecycle endpoints."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL")
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL lifecycle locking tests."
            )

        db_name = (make_url(cls.pg_url).database or "").strip()
        if db_name in {"face_attendance", "face_attendance_migration_test"}:
            raise RuntimeError(f"Refusing to run concurrency tests against {db_name!r}")

        cls.test_schema = f"test_e53732_{uuid.uuid4().hex[:12]}"
        cls.admin_engine = create_engine(cls.pg_url)
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.test_schema}"'))

        cls.engine = create_engine(cls.pg_url, pool_size=10, max_overflow=10)

        @event.listens_for(cls.engine, "connect")
        def _set_search_path(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{cls.test_schema}"')
            cursor.close()

        cls.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=cls.engine
        )
        Base.metadata.create_all(cls.engine)

    @classmethod
    def tearDownClass(cls):
        app.main.app.dependency_overrides.clear()
        if hasattr(cls, "engine"):
            Base.metadata.drop_all(cls.engine)
            cls.engine.dispose()
        if hasattr(cls, "admin_engine"):
            with cls.admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{cls.test_schema}" RESTRICT'))
            cls.admin_engine.dispose()

    def setUp(self):
        reset_device_auth_rate_limiter()
        reset_enroll_rate_limiter()

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE audit_logs, devices, institute_memberships, users, institutes RESTART IDENTITY CASCADE"
                )
            )

        db = self.SessionLocal()
        try:
            pw = hash_password("TestPass123!")
            inst = Institute(
                name="PG Lock Inst",
                slug="pg-lock-inst",
                email="pglock@example.invalid",
                timezone="UTC",
                status="APPROVED",
            )
            admin = User(
                name="PG Lock Admin",
                email="pglock-admin@example.invalid",
                password_hash=pw,
                is_active=True,
                token_version=1,
            )
            db.add_all([inst, admin])
            db.flush()
            db.add(
                InstituteMembership(
                    institute_id=inst.id,
                    user_id=admin.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                )
            )
            db.commit()
            self.inst_id = inst.id
            self.admin_id = admin.id
            self.admin_token = create_access_token(
                subject=str(admin.id),
                token_version=admin.token_version,
                scope=TOKEN_SCOPE_TENANT,
                institute_id=inst.id,
            )
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()

    def _create_device(self, identifier: str, status: str = "ACTIVE") -> int:
        db = self.SessionLocal()
        try:
            sec_hash = None
            if status in ("ACTIVE", "SUSPENDED"):
                _, sec_hash = generate_secure_token()
            dev = Device(
                institute_id=self.inst_id,
                device_name=f"Dev {identifier}",
                device_identifier=identifier,
                credential_hash=sec_hash,
                credential_version=1,
                status=status,
                created_by=self.admin_id,
            )
            db.add(dev)
            db.commit()
            db.refresh(dev)
            return dev.id
        finally:
            db.close()

    def _get_device_and_audits(self, device_id: int):
        db = self.SessionLocal()
        try:
            dev = db.query(Device).filter(Device.id == device_id).one()
            audits = (
                db.query(AuditLog)
                .filter(
                    AuditLog.entity_type == "device",
                    AuditLog.entity_id == str(device_id),
                )
                .order_by(AuditLog.id.asc())
                .all()
            )
            return dev, audits
        finally:
            db.close()

    def test_01_concurrent_suspension_and_credential_rotation(self):
        device_id = self._create_device("PG-LOCK-01", "ACTIVE")
        barrier = threading.Barrier(2)

        def _suspend():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/suspend",
                token=self.admin_token,
                json_body={"reason": "concurrent"},
            )

        def _rotate():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/rotate-secret",
                token=self.admin_token,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_s = pool.submit(_suspend)
            f_r = pool.submit(_rotate)
            st_s, _ = f_s.result()
            st_r, _ = f_r.result()

        dev, audits = self._get_device_and_audits(device_id)
        if st_s == 200 and st_r == 200:
            # Rotate ran first (cv: 1->2), then suspend (cv: 2->3)
            self.assertEqual(dev.status, "SUSPENDED")
            self.assertEqual(dev.credential_version, 3)
            self.assertEqual(
                [a.action for a in audits],
                ["DEVICE_SECRET_ROTATED", "DEVICE_SUSPENDED"],
            )
        else:
            # Suspend ran first (cv: 1->2), rotate saw SUSPENDED and returned 409
            self.assertEqual(st_s, 200)
            self.assertEqual(st_r, 409)
            self.assertEqual(dev.status, "SUSPENDED")
            self.assertEqual(dev.credential_version, 2)
            self.assertEqual([a.action for a in audits], ["DEVICE_SUSPENDED"])

    def test_02_concurrent_suspension_and_reactivation(self):
        device_id = self._create_device("PG-LOCK-02", "SUSPENDED")
        barrier = threading.Barrier(2)

        def _suspend():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/suspend",
                token=self.admin_token,
                json_body={"reason": "concurrent"},
            )

        def _reactivate():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/reactivate",
                token=self.admin_token,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_s = pool.submit(_suspend)
            f_re = pool.submit(_reactivate)
            st_s, _ = f_s.result()
            st_re, _ = f_re.result()

        dev, audits = self._get_device_and_audits(device_id)
        self.assertEqual(st_re, 200)
        if st_s == 200:
            # Reactivate ran first (SUSPENDED->ACTIVE, cv=1), then suspend (ACTIVE->SUSPENDED, cv=2)
            self.assertEqual(dev.status, "SUSPENDED")
            self.assertEqual(dev.credential_version, 2)
            self.assertEqual(
                [a.action for a in audits],
                ["DEVICE_REACTIVATED", "DEVICE_SUSPENDED"],
            )
        else:
            # Suspend ran first on SUSPENDED -> 409, reactivate -> ACTIVE (cv=1)
            self.assertEqual(st_s, 409)
            self.assertEqual(dev.status, "ACTIVE")
            self.assertEqual(dev.credential_version, 1)
            self.assertEqual([a.action for a in audits], ["DEVICE_REACTIVATED"])

    def test_03_concurrent_credential_rotations(self):
        device_id = self._create_device("PG-LOCK-03", "ACTIVE")
        barrier = threading.Barrier(2)

        def _rotate():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/rotate-secret",
                token=self.admin_token,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_rotate)
            f2 = pool.submit(_rotate)
            st1, _ = f1.result()
            st2, _ = f2.result()

        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        dev, audits = self._get_device_and_audits(device_id)
        self.assertEqual(dev.status, "ACTIVE")
        self.assertEqual(dev.credential_version, 3)
        self.assertEqual([a.details["credential_version"] for a in audits], [2, 3])

    def test_04_concurrent_revocation_and_suspension(self):
        device_id = self._create_device("PG-LOCK-04", "ACTIVE")
        barrier = threading.Barrier(2)

        def _revoke():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/revoke",
                token=self.admin_token,
                json_body={"reason": "revoked"},
            )

        def _suspend():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/suspend",
                token=self.admin_token,
                json_body={"reason": "suspended"},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rev = pool.submit(_revoke)
            f_susp = pool.submit(_suspend)
            st_rev, _ = f_rev.result()
            st_susp, _ = f_susp.result()

        dev, audits = self._get_device_and_audits(device_id)
        self.assertEqual(st_rev, 200)
        self.assertEqual(dev.status, "REVOKED")
        self.assertIsNone(dev.credential_hash)
        if st_susp == 200:
            self.assertEqual(dev.credential_version, 3)
            self.assertEqual(
                [a.action for a in audits], ["DEVICE_SUSPENDED", "DEVICE_REVOKED"]
            )
        else:
            self.assertEqual(st_susp, 409)
            self.assertEqual(dev.credential_version, 2)
            self.assertEqual([a.action for a in audits], ["DEVICE_REVOKED"])

    def test_05_concurrent_revocation_and_credential_rotation(self):
        device_id = self._create_device("PG-LOCK-05", "ACTIVE")
        barrier = threading.Barrier(2)

        def _revoke():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/revoke",
                token=self.admin_token,
                json_body={"reason": "revoked"},
            )

        def _rotate():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/rotate-secret",
                token=self.admin_token,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rev = pool.submit(_revoke)
            f_rot = pool.submit(_rotate)
            st_rev, _ = f_rev.result()
            st_rot, _ = f_rot.result()

        dev, audits = self._get_device_and_audits(device_id)
        self.assertEqual(st_rev, 200)
        self.assertEqual(dev.status, "REVOKED")
        self.assertIsNone(dev.credential_hash)
        if st_rot == 200:
            self.assertEqual(dev.credential_version, 3)
            self.assertEqual(
                [a.action for a in audits], ["DEVICE_SECRET_ROTATED", "DEVICE_REVOKED"]
            )
        else:
            self.assertEqual(st_rot, 409)
            self.assertEqual(dev.credential_version, 2)
            self.assertEqual([a.action for a in audits], ["DEVICE_REVOKED"])

    def test_06_concurrent_device_approval(self):
        device_id = self._create_device("PG-LOCK-06", "PENDING")
        barrier = threading.Barrier(2)

        def _approve():
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                f"/api/v1/devices/{device_id}/approve",
                token=self.admin_token,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_approve)
            f2 = pool.submit(_approve)
            st1, _ = f1.result()
            st2, _ = f2.result()

        self.assertEqual(sorted([st1, st2]), [200, 409])
        dev, audits = self._get_device_and_audits(device_id)
        self.assertEqual(dev.status, "ACTIVE")
        self.assertIsNotNone(dev.credential_hash)
        self.assertEqual(dev.credential_version, 1)
        self.assertEqual([a.action for a in audits], ["DEVICE_APPROVED"])


if __name__ == "__main__":
    unittest.main()
