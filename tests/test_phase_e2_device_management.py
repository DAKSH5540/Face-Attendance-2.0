import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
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
from app.api.auth import reset_login_rate_limiter
from app.api.devices import reset_enroll_rate_limiter
from app.core.security import hash_password
from app.core.tokens import hash_token, verify_token_hash
from app.database.base import Base
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.device_enrollment import DeviceEnrollment
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


def _http_request(
    method: str,
    path: str,
    *,
    query_string: str = "",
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
            "query_string": query_string.encode("utf-8"),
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


class PhaseE2DeviceManagementTestCase(unittest.TestCase):
    def setUp(self):
        reset_login_rate_limiter()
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
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        self.db = self.SessionLocal()
        pw = hash_password("TestPass123!")

        self.db.add_all(
            [
                Institute(
                    id=1, name="Inst A", slug="inst-a", email="a@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                Institute(
                    id=2, name="Inst B", slug="inst-b", email="b@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                User(
                    id=1, name="Super", email="super@example.invalid",
                    password_hash=pw, is_platform_super_admin=True, is_active=True, token_version=1,
                ),
                User(
                    id=2, name="Admin A", email="admina@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=3, name="Teacher A", email="teachera@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=4, name="Admin B", email="adminb@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=2, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(institute_id=1, user_id=3, role="TEACHER", is_active=True),
                InstituteMembership(institute_id=2, user_id=4, role="INSTITUTE_ADMIN", is_active=True),
            ]
        )
        self.db.commit()

        self.super_token = self._login("super@example.invalid")
        self.admin_a_token = self._login("admina@example.invalid")
        self.teacher_a_token = self._login("teachera@example.invalid")
        self.admin_b_token = self._login("adminb@example.invalid")

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        reset_enroll_rate_limiter()
        self.db.close()
        self.engine.dispose()

    def _login(self, email: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": "TestPass123!"},
        )
        self.assertEqual(st, 200)
        return body["access_token"]

    def test_01_rbac_and_tenant_isolation(self):
        # Unauthenticated, platform token, and non-admin tenant roles blocked
        st, _ = _http_request("GET", "/api/v1/devices")
        self.assertIn(st, (401, 403))
        st, _ = _http_request("GET", "/api/v1/devices", token=self.super_token)
        self.assertEqual(st, 403)
        st, _ = _http_request("GET", "/api/v1/devices", token=self.teacher_a_token)
        self.assertEqual(st, 403)
        st, _ = _http_request(
            "POST", "/api/v1/devices/enrollments", token=self.teacher_a_token, json_body={}
        )
        self.assertEqual(st, 403)

    def test_02_enrollment_single_use_expiry_and_duplicate_identifier(self):
        # Create enrollment
        st, enr = _http_request(
            "POST",
            "/api/v1/devices/enrollments",
            token=self.admin_a_token,
            json_body={"device_name_hint": "Main Gate", "expires_in_minutes": 15},
        )
        self.assertEqual(st, 201)
        code = enr["enrollment_code"]

        # Only hash is stored in DB
        enr_row = self.db.query(DeviceEnrollment).filter(DeviceEnrollment.id == enr["id"]).first()
        self.assertEqual(enr_row.code_hash, hash_token(code))
        self.assertNotEqual(enr_row.code_hash, code)

        # Enroll device -> PENDING, no credential_hash yet
        st, dev = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": code,
                "device_identifier": "MAC-GATE-01",
                "device_name": "Main Gate Kiosk",
            },
        )
        self.assertEqual(st, 201)
        self.assertEqual(dev["status"], "PENDING")
        self.assertNotIn("device_secret", dev)

        dev_row = self.db.query(Device).filter(Device.id == dev["id"]).first()
        self.assertIsNone(dev_row.credential_hash)

        # Single-use: reusing same code -> 409
        st, _ = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": code,
                "device_identifier": "MAC-GATE-02",
                "device_name": "Another",
            },
        )
        self.assertEqual(st, 409)

        # Duplicate device_identifier in same institute -> 409
        st, enr2 = _http_request(
            "POST", "/api/v1/devices/enrollments", token=self.admin_a_token, json_body={}
        )
        self.assertEqual(st, 201)
        st, _ = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": enr2["enrollment_code"],
                "device_identifier": "MAC-GATE-01",
                "device_name": "Dup",
            },
        )
        self.assertEqual(st, 409)

        # Expired code rejected
        st, enr_exp = _http_request(
            "POST", "/api/v1/devices/enrollments", token=self.admin_a_token, json_body={}
        )
        self.assertEqual(st, 201)
        exp_row = self.db.query(DeviceEnrollment).filter(DeviceEnrollment.id == enr_exp["id"]).first()
        exp_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.db.commit()

        st, _ = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": enr_exp["enrollment_code"],
                "device_identifier": "MAC-EXP-01",
                "device_name": "Expired",
            },
        )
        self.assertEqual(st, 400)

    def test_03_lifecycle_credentials_rotation_revocation_and_audit(self):
        _, enr = _http_request(
            "POST", "/api/v1/devices/enrollments", token=self.admin_a_token, json_body={}
        )
        _, dev = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": enr["enrollment_code"],
                "device_identifier": "KIOSK-1",
                "device_name": "Kiosk 1",
            },
        )
        dev_id = dev["id"]

        # Cross-institute admin gets 404
        st, _ = _http_request("GET", f"/api/v1/devices/{dev_id}", token=self.admin_b_token)
        self.assertEqual(st, 404)
        st, _ = _http_request("POST", f"/api/v1/devices/{dev_id}/approve", token=self.admin_b_token)
        self.assertEqual(st, 404)

        # Approve -> ACTIVE + one-time secret
        st, app_resp = _http_request(
            "POST", f"/api/v1/devices/{dev_id}/approve", token=self.admin_a_token
        )
        self.assertEqual(st, 200)
        secret_1 = app_resp["device_secret"]
        self.assertEqual(app_resp["device"]["status"], "ACTIVE")
        self.assertEqual(app_resp["device"]["credential_version"], 1)

        self.db.expire_all()
        dev_row = self.db.query(Device).filter(Device.id == dev_id).first()
        self.assertTrue(verify_token_hash(secret_1, dev_row.credential_hash))

        # GET never exposes credential_hash or device_secret
        st, summary = _http_request("GET", f"/api/v1/devices/{dev_id}", token=self.admin_a_token)
        self.assertEqual(st, 200)
        self.assertNotIn("credential_hash", summary)
        self.assertNotIn("device_secret", summary)

        # Rotate secret -> credential_version=2, old secret invalid
        st, rot_resp = _http_request(
            "POST", f"/api/v1/devices/{dev_id}/rotate-secret", token=self.admin_a_token
        )
        self.assertEqual(st, 200)
        secret_2 = rot_resp["device_secret"]
        self.assertNotEqual(secret_1, secret_2)
        self.assertEqual(rot_resp["device"]["credential_version"], 2)

        self.db.expire_all()
        dev_row = self.db.query(Device).filter(Device.id == dev_id).first()
        self.assertFalse(verify_token_hash(secret_1, dev_row.credential_hash))
        self.assertTrue(verify_token_hash(secret_2, dev_row.credential_hash))

        # Suspend -> credential_version=3, retains credential_hash
        st, susp_resp = _http_request(
            "POST",
            f"/api/v1/devices/{dev_id}/suspend",
            token=self.admin_a_token,
            json_body={"reason": "Maintenance"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(susp_resp["status"], "SUSPENDED")
        self.assertEqual(susp_resp["credential_version"], 3)

        self.db.expire_all()
        dev_row = self.db.query(Device).filter(Device.id == dev_id).first()
        self.assertTrue(verify_token_hash(secret_2, dev_row.credential_hash))

        # Rotate while suspended -> 409
        st, _ = _http_request(
            "POST", f"/api/v1/devices/{dev_id}/rotate-secret", token=self.admin_a_token
        )
        self.assertEqual(st, 409)

        # Reactivate -> ACTIVE
        st, react_resp = _http_request(
            "POST", f"/api/v1/devices/{dev_id}/reactivate", token=self.admin_a_token
        )
        self.assertEqual(st, 200)
        self.assertEqual(react_resp["status"], "ACTIVE")

        # Revoke -> REVOKED, credential_hash=NULL, credential_version=4, cannot reactivate
        st, rev_resp = _http_request(
            "POST",
            f"/api/v1/devices/{dev_id}/revoke",
            token=self.admin_a_token,
            json_body={"reason": "Lost"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(rev_resp["status"], "REVOKED")
        self.assertEqual(rev_resp["credential_version"], 4)
        self.assertIsNotNone(rev_resp["revoked_at"])

        self.db.expire_all()
        dev_row = self.db.query(Device).filter(Device.id == dev_id).first()
        self.assertIsNone(dev_row.credential_hash)
        self.assertFalse(verify_token_hash(secret_2, dev_row.credential_hash))

        st, _ = _http_request(
            "POST", f"/api/v1/devices/{dev_id}/reactivate", token=self.admin_a_token
        )
        self.assertEqual(st, 409)

        # Verify all 7 audit log actions recorded with proper attribution and no leaked secrets
        audit_rows = self.db.query(AuditLog).filter(AuditLog.institute_id == 1).all()
        actions = {r.action for r in audit_rows}
        self.assertEqual(
            actions,
            {
                "DEVICE_ENROLLMENT_CREATED",
                "DEVICE_ENROLLED",
                "DEVICE_APPROVED",
                "DEVICE_SECRET_ROTATED",
                "DEVICE_SUSPENDED",
                "DEVICE_REACTIVATED",
                "DEVICE_REVOKED",
            },
        )
        enrolled_audit = next(r for r in audit_rows if r.action == "DEVICE_ENROLLED")
        self.assertEqual(enrolled_audit.actor_user_id, 2)
        self.assertIsNone(enrolled_audit.actor_device_id)
        self.assertEqual(enrolled_audit.details.get("initiated_via"), "public_enrollment")
        for row in audit_rows:
            serialized = json.dumps(row.details or {})
            self.assertNotIn(secret_1, serialized)
            self.assertNotIn(secret_2, serialized)
            self.assertNotIn(enr["enrollment_code"], serialized)

    def test_04_rate_limit_on_public_enroll(self):
        for _ in range(10):
            st, _ = _http_request(
                "POST",
                "/api/v1/devices/enroll",
                json_body={
                    "enrollment_code": "invalid-code",
                    "device_identifier": "X",
                    "device_name": "X",
                },
            )
            self.assertEqual(st, 404)

        st, _ = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": "invalid-code",
                "device_identifier": "X",
                "device_name": "X",
            },
        )
        self.assertEqual(st, 429)


class PostgresDeviceManagementTestCase(unittest.TestCase):
    """Isolated PostgreSQL tests for Migration 4 constraints and enrollment row locking."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL device management tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e2_dev_{uuid.uuid4().hex[:8]}"
        cls.admin_engine = create_engine(cls.pg_url)
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.test_schema}"'))

        cls.engine = create_engine(
            cls.pg_url,
            connect_args={"options": f"-csearch_path={cls.test_schema}"},
        )
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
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

    def test_pg_constraints_and_enrollment_flow(self):
        reset_enroll_rate_limiter()

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        db = self.SessionLocal()
        try:
            pw = hash_password("TestPass123!")
            db.add_all(
                [
                    Institute(
                        id=1, name="PG Inst", slug="pg-inst", email="pg@example.invalid",
                        timezone="Asia/Kolkata", status="APPROVED",
                    ),
                    User(
                        id=1, name="PG Admin", email="pgadmin@example.invalid",
                        password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                    ),
                ]
            )
            db.flush()
            db.add(InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True))
            db.commit()

            with self.engine.begin() as conn:
                for tbl in ("institutes", "users"):
                    conn.execute(
                        text(
                            f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                        )
                    )

            st, tok_resp = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "pgadmin@example.invalid", "password": "TestPass123!"},
            )
            self.assertEqual(st, 200)
            token = tok_resp["access_token"]

            st, enr = _http_request(
                "POST", "/api/v1/devices/enrollments", token=token, json_body={}
            )
            self.assertEqual(st, 201)

            st, dev = _http_request(
                "POST",
                "/api/v1/devices/enroll",
                json_body={
                    "enrollment_code": enr["enrollment_code"],
                    "device_identifier": "PG-DEV-1",
                    "device_name": "PG Kiosk",
                },
            )
            self.assertEqual(st, 201)

            # ck_devices_active_credential rejects ACTIVE device with NULL credential_hash
            with self.engine.connect() as conn:
                trans = conn.begin()
                try:
                    with self.assertRaises(IntegrityError) as err_ctx:
                        conn.execute(
                            text(
                                "INSERT INTO devices (institute_id, device_name, device_identifier, credential_hash, status) "
                                "VALUES (1, 'Bad', 'BAD-1', NULL, 'ACTIVE')"
                            )
                        )
                    self.assertEqual(getattr(err_ctx.exception.orig, "pgcode", None), "23514")
                finally:
                    trans.rollback()

                # fk_device_enrollments_institute_device RESTRICT prevents deleting referenced device
                trans = conn.begin()
                try:
                    with self.assertRaises(IntegrityError) as err_ctx2:
                        conn.execute(text("DELETE FROM devices WHERE id = :id"), {"id": dev["id"]})
                    self.assertEqual(getattr(err_ctx2.exception.orig, "pgcode", None), "23001")
                finally:
                    trans.rollback()

            # Concurrent consumption of the same enrollment code creates exactly 1 device
            st_c, enr_conc = _http_request(
                "POST", "/api/v1/devices/enrollments", token=token, json_body={}
            )
            self.assertEqual(st_c, 201)
            conc_code = enr_conc["enrollment_code"]
            barrier = threading.Barrier(2)

            def _enroll_worker(suffix: str):
                barrier.wait(timeout=10)
                return _http_request(
                    "POST",
                    "/api/v1/devices/enroll",
                    json_body={
                        "enrollment_code": conc_code,
                        "device_identifier": f"PG-CONC-{suffix}",
                        "device_name": f"Conc {suffix}",
                    },
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_enroll_worker, "1")
                f2 = pool.submit(_enroll_worker, "2")
                conc_results = sorted(st for st, _ in (f1.result(), f2.result()))
            self.assertEqual(conc_results, [201, 409])
        finally:
            app.main.app.dependency_overrides.clear()
            db.close()


if __name__ == "__main__":
    unittest.main()
