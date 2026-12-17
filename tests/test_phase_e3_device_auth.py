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

from jose import JWTError, jwt
from sqlalchemy import BigInteger, create_engine, text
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
from app.api.auth import reset_login_rate_limiter
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.devices import reset_enroll_rate_limiter
from app.core.auth import (
    DEVICE_TOKEN_TYPE,
    TOKEN_SCOPE_DEVICE,
    create_device_access_token,
    decode_access_token,
    decode_device_access_token,
)
from app.core.config import (
    ALGORITHM,
    DEVICE_TOKEN_AUDIENCE,
    JWT_ISSUER,
    SECRET_KEY,
)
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


class PhaseE3DeviceAuthTestCase(unittest.TestCase):
    def setUp(self):
        reset_login_rate_limiter()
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
                    timezone="Asia/Kolkata", status="SUSPENDED",
                ),
                User(
                    id=1, name="Admin A", email="admina@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add(InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True))

        self.active_secret, active_hash = generate_secure_token()
        self.susp_secret, susp_hash = generate_secure_token()
        self.unapp_secret, unapp_hash = generate_secure_token()

        self.db.add_all(
            [
                Device(
                    id=1, institute_id=1, device_name="Active Gate", device_identifier="GATE-ACTIVE",
                    credential_hash=active_hash, credential_version=1, status="ACTIVE",
                ),
                Device(
                    id=2, institute_id=1, device_name="Pending Gate", device_identifier="GATE-PENDING",
                    credential_hash=None, credential_version=1, status="PENDING",
                ),
                Device(
                    id=3, institute_id=1, device_name="Suspended Gate", device_identifier="GATE-SUSP",
                    credential_hash=susp_hash, credential_version=2, status="SUSPENDED",
                ),
                Device(
                    id=4, institute_id=1, device_name="Revoked Gate", device_identifier="GATE-REV",
                    credential_hash=None, credential_version=3, status="REVOKED",
                    revoked_at=datetime.now(timezone.utc),
                ),
                Device(
                    id=5, institute_id=2, device_name="Unapproved Inst Gate", device_identifier="GATE-UNAPP",
                    credential_hash=unapp_hash, credential_version=1, status="ACTIVE",
                ),
            ]
        )
        self.db.commit()

        st, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": "admina@example.invalid", "password": "TestPass123!"},
        )
        self.assertEqual(st, 200)
        self.admin_token = body["access_token"]

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        reset_device_auth_rate_limiter()
        reset_enroll_rate_limiter()
        self.db.close()
        self.engine.dispose()

    def test_01_valid_token_exchange_me_and_audit_no_leakage(self):
        st, resp = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "inst-a",
                "device_identifier": "GATE-ACTIVE",
                "device_secret": self.active_secret,
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(resp["token_type"], "bearer")
        self.assertEqual(resp["device_id"], 1)
        self.assertEqual(resp["institute_id"], 1)
        token = resp["access_token"]

        payload = decode_device_access_token(token)
        self.assertEqual(payload["sub"], "1")
        self.assertEqual(payload["inst_id"], 1)
        self.assertEqual(payload["scope"], TOKEN_SCOPE_DEVICE)
        self.assertEqual(payload["token_type"], DEVICE_TOKEN_TYPE)
        self.assertEqual(payload["aud"], DEVICE_TOKEN_AUDIENCE)
        self.assertEqual(payload["iss"], JWT_ISSUER)
        self.assertEqual(payload["cv"], 1)

        # GET /device/me returns safe metadata only
        st_me, me = _http_request("GET", "/api/v1/device/me", token=token)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["device_id"], 1)
        self.assertEqual(me["institute_id"], 1)
        self.assertEqual(me["device_identifier"], "GATE-ACTIVE")
        self.assertNotIn("credential_hash", me)
        self.assertNotIn("device_secret", me)

        # Audit log recorded without raw secret or JWT
        audit = (
            self.db.query(AuditLog)
            .filter(AuditLog.action == "DEVICE_AUTH_SUCCEEDED", AuditLog.actor_device_id == 1)
            .first()
        )
        self.assertIsNotNone(audit)
        serialized = json.dumps(audit.details or {})
        self.assertNotIn(self.active_secret, serialized)
        self.assertNotIn(token, serialized)

    def test_02_generic_401_for_invalid_status_secret_unknown_or_unapproved(self):
        cases = [
            ("inst-a", "GATE-ACTIVE", "wrong-secret"),
            ("inst-a", "UNKNOWN-DEV", self.active_secret),
            ("unknown-inst", "GATE-ACTIVE", self.active_secret),
            ("inst-a", "GATE-PENDING", "any-secret"),
            ("inst-a", "GATE-SUSP", self.susp_secret),
            ("inst-a", "GATE-REV", "any-secret"),
            ("inst-b", "GATE-UNAPP", self.unapp_secret),
        ]
        for slug, dev_id, sec in cases:
            st, body = _http_request(
                "POST",
                "/api/v1/device/auth/token",
                json_body={
                    "institute_slug": slug,
                    "device_identifier": dev_id,
                    "device_secret": sec,
                },
            )
            self.assertEqual(st, 401, f"Expected 401 for {(slug, dev_id)}, got {st}: {body}")
            self.assertEqual(body["detail"], "Invalid device credentials")

        # Unknown identifiers did not create unbounded audit rows
        unknown_audits = (
            self.db.query(AuditLog)
            .filter(AuditLog.action == "DEVICE_AUTH_FAILED", AuditLog.institute_id.is_(None))
            .count()
        )
        self.assertEqual(unknown_audits, 0)

    def test_03_token_mutual_exclusion_and_claim_validation(self):
        device_jwt = create_device_access_token(device_id=1, institute_id=1, credential_version=1)

        # Device JWT rejected by human endpoints
        for path in ("/api/v1/me", "/api/v1/devices", "/api/v1/classes"):
            st, _ = _http_request("GET", path, token=device_jwt)
            self.assertEqual(st, 401)
        with self.assertRaises((JWTError, ValueError)):
            decode_access_token(device_jwt)

        # Human JWT rejected by device dependency
        st, _ = _http_request("GET", "/api/v1/device/me", token=self.admin_token)
        self.assertEqual(st, 401)

        # Wrong aud, iss, scope, token_type, expired, tampered, cross-institute mismatch
        now = datetime.now(timezone.utc)
        base_claims = {
            "sub": "1",
            "inst_id": 1,
            "scope": TOKEN_SCOPE_DEVICE,
            "token_type": DEVICE_TOKEN_TYPE,
            "aud": DEVICE_TOKEN_AUDIENCE,
            "iss": JWT_ISSUER,
            "cv": 1,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
            "jti": "jti-test",
        }
        bad_variants = [
            {**base_claims, "aud": "wrong-aud"},
            {**base_claims, "iss": "wrong-iss"},
            {**base_claims, "scope": "tenant"},
            {**base_claims, "token_type": "human_access"},
            {**base_claims, "exp": int((now - timedelta(minutes=1)).timestamp())},
            {**base_claims, "inst_id": 2},
        ]
        for claims in bad_variants:
            tok = jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)
            st, _ = _http_request("GET", "/api/v1/device/me", token=tok)
            self.assertEqual(st, 401)

        tampered = device_jwt[:-4] + "XXXX"
        st, _ = _http_request("GET", "/api/v1/device/me", token=tampered)
        self.assertEqual(st, 401)

    def test_04_invalidation_on_rotation_suspension_and_revocation(self):
        st, resp = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "inst-a",
                "device_identifier": "GATE-ACTIVE",
                "device_secret": self.active_secret,
            },
        )
        self.assertEqual(st, 200)
        tok1 = resp["access_token"]

        # Rotate secret -> tok1 invalidated (401)
        st_rot, rot = _http_request(
            "POST", "/api/v1/devices/1/rotate-secret", token=self.admin_token
        )
        self.assertEqual(st_rot, 200)
        new_secret = rot["device_secret"]

        st, _ = _http_request("GET", "/api/v1/device/me", token=tok1)
        self.assertEqual(st, 401)

        # Exchange with new_secret succeeds -> tok2
        st, resp2 = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "inst-a",
                "device_identifier": "GATE-ACTIVE",
                "device_secret": new_secret,
            },
        )
        self.assertEqual(st, 200)
        tok2 = resp2["access_token"]

        # Suspend -> tok2 invalidated (403)
        st_susp, _ = _http_request(
            "POST", "/api/v1/devices/1/suspend", token=self.admin_token, json_body={}
        )
        self.assertEqual(st_susp, 200)
        st, _ = _http_request("GET", "/api/v1/device/me", token=tok2)
        self.assertEqual(st, 403)

        # Reactivate -> new token works, old tok2 still rejected (cv changed)
        st_react, _ = _http_request(
            "POST", "/api/v1/devices/1/reactivate", token=self.admin_token
        )
        self.assertEqual(st_react, 200)
        st, _ = _http_request("GET", "/api/v1/device/me", token=tok2)
        self.assertEqual(st, 401)

        st, resp3 = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "inst-a",
                "device_identifier": "GATE-ACTIVE",
                "device_secret": new_secret,
            },
        )
        self.assertEqual(st, 200)
        tok3 = resp3["access_token"]

        # Revoke -> tok3 invalidated (403)
        st_rev, _ = _http_request(
            "POST", "/api/v1/devices/1/revoke", token=self.admin_token, json_body={}
        )
        self.assertEqual(st_rev, 200)
        st, _ = _http_request("GET", "/api/v1/device/me", token=tok3)
        self.assertEqual(st, 403)

    def test_05_rate_limit_on_token_exchange(self):
        for _ in range(20):
            st, _ = _http_request(
                "POST",
                "/api/v1/device/auth/token",
                json_body={
                    "institute_slug": "inst-a",
                    "device_identifier": "GATE-ACTIVE",
                    "device_secret": "bad",
                },
            )
            self.assertEqual(st, 401)

        st, _ = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "inst-a",
                "device_identifier": "GATE-ACTIVE",
                "device_secret": "bad",
            },
        )
        self.assertEqual(st, 429)


class PostgresDeviceAuthConcurrencyTestCase(unittest.TestCase):
    """Isolated PostgreSQL concurrency test for token exchange vs secret rotation/revocation."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL device auth tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e3_dauth_{uuid.uuid4().hex[:8]}"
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

    def test_concurrent_token_exchange_and_rotation_safe(self):
        reset_device_auth_rate_limiter()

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
            secret, sec_hash = generate_secure_token()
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
            db.add_all(
                [
                    InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True),
                    Device(
                        id=1, institute_id=1, device_name="PG Gate", device_identifier="PG-GATE-1",
                        credential_hash=sec_hash, credential_version=1, status="ACTIVE",
                    ),
                ]
            )
            db.commit()

            with self.engine.begin() as conn:
                for tbl in ("institutes", "users", "devices"):
                    conn.execute(
                        text(
                            f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                        )
                    )

            st_login, login_body = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "pgadmin@example.invalid", "password": "TestPass123!"},
            )
            self.assertEqual(st_login, 200)
            admin_token = login_body["access_token"]

            barrier = threading.Barrier(2)

            def _exchange():
                barrier.wait(timeout=10)
                return _http_request(
                    "POST",
                    "/api/v1/device/auth/token",
                    json_body={
                        "institute_slug": "pg-inst",
                        "device_identifier": "PG-GATE-1",
                        "device_secret": secret,
                    },
                )

            def _rotate():
                barrier.wait(timeout=10)
                return _http_request(
                    "POST",
                    "/api/v1/devices/1/rotate-secret",
                    token=admin_token,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_ex = pool.submit(_exchange)
                f_rot = pool.submit(_rotate)
                ex_st, ex_body = f_ex.result()
                rot_st, _ = f_rot.result()

            self.assertEqual(rot_st, 200)
            self.assertIn(ex_st, (200, 401))
            if ex_st == 200:
                # If token was issued before rotation committed, /device/me must now reject it
                me_st, _ = _http_request("GET", "/api/v1/device/me", token=ex_body["access_token"])
                self.assertEqual(me_st, 401)
        finally:
            app.main.app.dependency_overrides.clear()
            db.close()


if __name__ == "__main__":
    unittest.main()
