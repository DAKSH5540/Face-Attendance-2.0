import asyncio
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from jose import jwt
from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.main  # noqa: F401
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.device_sync import reset_device_sync_rate_limiter
from app.api.devices import reset_enroll_rate_limiter
from app.core.auth import (
    DEVICE_TOKEN_TYPE,
    TOKEN_SCOPE_DEVICE,
    TOKEN_SCOPE_TENANT,
    create_access_token,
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
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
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


class PhaseE5372DeviceSecurityRegressionTestCase(unittest.TestCase):
    """Endpoint-level device security regression tests (SQLite in-memory)."""

    PROTECTED_ENDPOINTS = (
        ("POST", "/api/v1/device/attendance/batch"),
        ("GET", "/api/v1/device/embeddings/snapshot"),
        ("GET", "/api/v1/device/embeddings/changes"),
        ("GET", "/api/v1/device/students/snapshot"),
        ("GET", "/api/v1/device/students/changes"),
    )

    def setUp(self):
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()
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
        self.inst_a = Institute(
            name="Security Audit Inst A",
            slug="sec-inst-a",
            email="inst-a@sec.test",
            status="APPROVED",
            timezone="UTC",
        )
        self.inst_b = Institute(
            name="Security Audit Inst B",
            slug="sec-inst-b",
            email="inst-b@sec.test",
            status="APPROVED",
            timezone="UTC",
        )
        self.db.add_all([self.inst_a, self.inst_b])
        self.db.flush()

        self.admin_a = User(
            name="Admin A",
            email="admin-a@sec.test",
            password_hash=pw,
            is_active=True,
            token_version=1,
        )
        self.admin_b = User(
            name="Admin B",
            email="admin-b@sec.test",
            password_hash=pw,
            is_active=True,
            token_version=1,
        )
        self.db.add_all([self.admin_a, self.admin_b])
        self.db.flush()

        self.db.add_all(
            [
                InstituteMembership(
                    user_id=self.admin_a.id,
                    institute_id=self.inst_a.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                ),
                InstituteMembership(
                    user_id=self.admin_b.id,
                    institute_id=self.inst_b.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                ),
            ]
        )

        cls_a = Classroom(institute_id=self.inst_a.id, name="Class A")
        cls_b = Classroom(institute_id=self.inst_b.id, name="Class B")
        self.db.add_all([cls_a, cls_b])
        self.db.flush()

        sec_cls_a = Section(
            institute_id=self.inst_a.id, class_id=cls_a.id, name="Sec A"
        )
        sec_cls_b = Section(
            institute_id=self.inst_b.id, class_id=cls_b.id, name="Sec B"
        )
        self.db.add_all([sec_cls_a, sec_cls_b])
        self.db.flush()

        self.student_a = Student(
            institute_id=self.inst_a.id,
            roll_number="A-001",
            name="Student A",
            class_id=cls_a.id,
            section_id=sec_cls_a.id,
            status="ACTIVE",
        )
        self.student_b = Student(
            institute_id=self.inst_b.id,
            roll_number="B-001",
            name="Student B",
            class_id=cls_b.id,
            section_id=sec_cls_b.id,
            status="ACTIVE",
        )
        self.db.add_all([self.student_a, self.student_b])

        self.secret_a, hash_a = generate_secure_token()
        self.secret_b, hash_b = generate_secure_token()
        self.device_a = Device(
            institute_id=self.inst_a.id,
            device_name="Gate A",
            device_identifier="GATE-SEC-A",
            credential_hash=hash_a,
            credential_version=1,
            status="ACTIVE",
            created_by=self.admin_a.id,
        )
        self.device_b = Device(
            institute_id=self.inst_b.id,
            device_name="Gate B",
            device_identifier="GATE-SEC-B",
            credential_hash=hash_b,
            credential_version=1,
            status="ACTIVE",
            created_by=self.admin_b.id,
        )
        self.db.add_all([self.device_a, self.device_b])
        self.db.commit()
        self.db.refresh(self.device_a)
        self.db.refresh(self.device_b)

        self.admin_a_token = create_access_token(
            subject=str(self.admin_a.id),
            token_version=self.admin_a.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=self.inst_a.id,
        )

    def tearDown(self):
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()
        reset_enroll_rate_limiter()

    def _exchange_token(self, institute_slug: str, identifier: str, secret: str) -> str:
        st, resp = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": institute_slug,
                "device_identifier": identifier,
                "device_secret": secret,
            },
        )
        self.assertEqual(st, 200)
        return resp["access_token"]

    def _call_protected_endpoint(
        self,
        method: str,
        path: str,
        *,
        token: str,
        student_id: int,
        event_suffix: str,
    ):
        if method == "POST":
            return _http_request(
                "POST",
                path,
                token=token,
                json_body={
                    "events": [
                        {
                            "client_event_id": f"evt-{event_suffix}",
                            "student_id": student_id,
                            "device_event_time": datetime.now(timezone.utc).isoformat(),
                            "confidence_score": 0.92,
                        }
                    ]
                },
            )
        return _http_request("GET", path, token=token)

    def _assert_all_protected_endpoints_allow(self, token: str, student_id: int, tag: str):
        for idx, (method, path) in enumerate(self.PROTECTED_ENDPOINTS):
            st, _ = self._call_protected_endpoint(
                method,
                path,
                token=token,
                student_id=student_id,
                event_suffix=f"{tag}-{idx}",
            )
            self.assertEqual(st, 200, f"Expected 200 for {method} {path}, got {st}")

    def _assert_all_protected_endpoints_reject(
        self, token: str, student_id: int, expected_status: int, tag: str
    ):
        for idx, (method, path) in enumerate(self.PROTECTED_ENDPOINTS):
            st, _ = self._call_protected_endpoint(
                method,
                path,
                token=token,
                student_id=student_id,
                event_suffix=f"{tag}-{idx}",
            )
            self.assertEqual(
                st,
                expected_status,
                f"Expected {expected_status} for {method} {path}, got {st}",
            )

    def test_01_endpoint_lifecycle_suspension_stops_existing_tokens_immediately(self):
        device_token = self._exchange_token("sec-inst-a", "GATE-SEC-A", self.secret_a)
        self._assert_all_protected_endpoints_allow(
            device_token, self.student_a.id, "pre-susp"
        )

        st_susp, _ = _http_request(
            "POST",
            f"/api/v1/devices/{self.device_a.id}/suspend",
            token=self.admin_a_token,
            json_body={"reason": "Security audit check"},
        )
        self.assertEqual(st_susp, 200)

        # Existing token rejected immediately on all 5 sync/attendance endpoints
        self._assert_all_protected_endpoints_reject(
            device_token, self.student_a.id, 403, "during-susp"
        )

        # Suspended device cannot obtain a new token
        st_auth, _ = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "sec-inst-a",
                "device_identifier": "GATE-SEC-A",
                "device_secret": self.secret_a,
            },
        )
        self.assertEqual(st_auth, 401)

        # Even after reactivation, pre-suspension JWT remains invalid (cv incremented)
        st_react, _ = _http_request(
            "POST",
            f"/api/v1/devices/{self.device_a.id}/reactivate",
            token=self.admin_a_token,
        )
        self.assertEqual(st_react, 200)
        self._assert_all_protected_endpoints_reject(
            device_token, self.student_a.id, 401, "post-react-old-tok"
        )

    def test_02_endpoint_lifecycle_revocation_stops_existing_tokens_and_reauth(self):
        device_token = self._exchange_token("sec-inst-a", "GATE-SEC-A", self.secret_a)
        self._assert_all_protected_endpoints_allow(
            device_token, self.student_a.id, "pre-rev"
        )

        st_rev, _ = _http_request(
            "POST",
            f"/api/v1/devices/{self.device_a.id}/revoke",
            token=self.admin_a_token,
            json_body={"reason": "Compromised terminal"},
        )
        self.assertEqual(st_rev, 200)

        # Existing token rejected immediately on all 5 sync/attendance endpoints
        self._assert_all_protected_endpoints_reject(
            device_token, self.student_a.id, 403, "post-rev"
        )

        # Revoked device cannot authenticate again
        st_auth, _ = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "sec-inst-a",
                "device_identifier": "GATE-SEC-A",
                "device_secret": self.secret_a,
            },
        )
        self.assertEqual(st_auth, 401)

    def test_03_endpoint_lifecycle_secret_rotation_invalidates_old_jwt_immediately(self):
        old_token = self._exchange_token("sec-inst-a", "GATE-SEC-A", self.secret_a)
        self._assert_all_protected_endpoints_allow(
            old_token, self.student_a.id, "pre-rot"
        )

        st_rot, rot_body = _http_request(
            "POST",
            f"/api/v1/devices/{self.device_a.id}/rotate-secret",
            token=self.admin_a_token,
        )
        self.assertEqual(st_rot, 200)
        new_secret = rot_body["device_secret"]

        # Old JWT rejected immediately with 401 on all 5 endpoints
        self._assert_all_protected_endpoints_reject(
            old_token, self.student_a.id, 401, "post-rot-old-tok"
        )

        # Old secret rejected on token exchange
        st_old_auth, _ = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "sec-inst-a",
                "device_identifier": "GATE-SEC-A",
                "device_secret": self.secret_a,
            },
        )
        self.assertEqual(st_old_auth, 401)

        # New secret works on token exchange and all 5 endpoints
        new_token = self._exchange_token("sec-inst-a", "GATE-SEC-A", new_secret)
        self._assert_all_protected_endpoints_allow(
            new_token, self.student_a.id, "post-rot-new-tok"
        )

    def test_04_expired_device_jwt_rejected_with_401_on_all_endpoints(self):
        now = datetime.now(timezone.utc)
        expired_claims = {
            "sub": str(self.device_a.id),
            "inst_id": self.inst_a.id,
            "scope": TOKEN_SCOPE_DEVICE,
            "token_type": DEVICE_TOKEN_TYPE,
            "aud": DEVICE_TOKEN_AUDIENCE,
            "iss": JWT_ISSUER,
            "cv": self.device_a.credential_version,
            "iat": int((now - timedelta(minutes=30)).timestamp()),
            "exp": int((now - timedelta(minutes=1)).timestamp()),
            "jti": "expired-device-jwt-test",
        }
        expired_token = jwt.encode(expired_claims, SECRET_KEY, algorithm=ALGORITHM)

        self._assert_all_protected_endpoints_reject(
            expired_token, self.student_a.id, 401, "expired-jwt"
        )

    def test_05_institute_suspension_blocks_own_device_without_affecting_other_institute(self):
        token_a = self._exchange_token("sec-inst-a", "GATE-SEC-A", self.secret_a)
        token_b = self._exchange_token("sec-inst-b", "GATE-SEC-B", self.secret_b)

        self._assert_all_protected_endpoints_allow(
            token_a, self.student_a.id, "inst-a-pre"
        )
        self._assert_all_protected_endpoints_allow(
            token_b, self.student_b.id, "inst-b-pre"
        )

        # Suspend Institute A in the database
        inst_a_row = self.db.query(Institute).filter(Institute.id == self.inst_a.id).one()
        inst_a_row.status = "SUSPENDED"
        self.db.commit()

        # Institute A's existing token is immediately rejected (403)
        self._assert_all_protected_endpoints_reject(
            token_a, self.student_a.id, 403, "inst-a-susp"
        )
        st_me_a, _ = _http_request("GET", "/api/v1/device/me", token=token_a)
        self.assertEqual(st_me_a, 403)

        # Institute A's device cannot obtain a new token while institute is suspended
        st_auth_a, _ = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "sec-inst-a",
                "device_identifier": "GATE-SEC-A",
                "device_secret": self.secret_a,
            },
        )
        self.assertEqual(st_auth_a, 401)

        # Unrelated Institute B remains completely unaffected
        self._assert_all_protected_endpoints_allow(
            token_b, self.student_b.id, "inst-b-post"
        )
        st_me_b, _ = _http_request("GET", "/api/v1/device/me", token=token_b)
        self.assertEqual(st_me_b, 200)

    def test_06_secret_rotation_commit_failure_rolls_back_atomically(self):
        pre_token = self._exchange_token("sec-inst-a", "GATE-SEC-A", self.secret_a)

        self.db.expire_all()
        before_dev = self.db.query(Device).filter(Device.id == self.device_a.id).one()
        original_hash = before_dev.credential_hash
        original_version = before_dev.credential_version

        original_commit = Session.commit

        def failing_commit(session_self):
            session_self.rollback()
            raise SQLAlchemyError("Simulated database commit failure during rotation")

        with patch.object(Session, "commit", autospec=True, side_effect=failing_commit):
            with self.assertRaises(SQLAlchemyError):
                _http_request(
                    "POST",
                    f"/api/v1/devices/{self.device_a.id}/rotate-secret",
                    token=self.admin_a_token,
                )

        # Restore original commit is automatic after patch exits; verify DB state intact
        self.assertIs(Session.commit, original_commit)
        self.db.expire_all()
        after_dev = self.db.query(Device).filter(Device.id == self.device_a.id).one()
        self.assertEqual(after_dev.credential_hash, original_hash)
        self.assertEqual(after_dev.credential_version, original_version)
        self.assertEqual(after_dev.status, "ACTIVE")

        rotation_audits = (
            self.db.query(AuditLog)
            .filter(
                AuditLog.entity_type == "device",
                AuditLog.entity_id == str(self.device_a.id),
                AuditLog.action == "DEVICE_SECRET_ROTATED",
            )
            .count()
        )
        self.assertEqual(rotation_audits, 0)

        # Existing token and existing secret remain valid after rolled-back rotation
        self._assert_all_protected_endpoints_allow(
            pre_token, self.student_a.id, "after-rollback"
        )
        post_rollback_token = self._exchange_token(
            "sec-inst-a", "GATE-SEC-A", self.secret_a
        )
        self.assertTrue(bool(post_rollback_token))


if __name__ == "__main__":
    unittest.main()
