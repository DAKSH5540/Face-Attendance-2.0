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
from app.models.audit_log import AuditLog
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


def _request(method: str, path: str, *, payload: dict = None, token: str = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = []
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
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
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50013),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestInstituteProfile(unittest.TestCase):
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
            self.inst_a = Institute(
                name="Alpha Academy",
                slug="alpha-academy",
                email="contact@alpha.edu",
                phone="+91 9876543210",
                address="123 Alpha Road",
                timezone="Asia/Kolkata",
                status="APPROVED",
            )
            self.inst_b = Institute(
                name="Beta School",
                slug="beta-school",
                email="contact@beta.edu",
                status="APPROVED",
            )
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
            db.commit()

            self.inst_a_id = self.inst_a.id
            self.inst_b_id = self.inst_b.id

            self.token_a = create_access_token(str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a_id)
            self.token_b = create_access_token(str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b_id)
            self.token_teacher_a = create_access_token(str(self.teacher_a.id), self.teacher_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a_id)
            self.token_platform = create_access_token(str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM)
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_get_and_update_own_institute_profile(self):
        s_get, data_get = _request("GET", "/api/v1/institute/profile", token=self.token_a)
        self.assertEqual(s_get, 200)
        self.assertEqual(data_get["id"], self.inst_a_id)
        self.assertEqual(data_get["slug"], "alpha-academy")
        self.assertEqual(data_get["status"], "APPROVED")

        s_put, data_put = _request(
            "PUT",
            "/api/v1/institute/profile",
            token=self.token_a,
            payload={
                "name": "Alpha Academy International",
                "email": "OFFICE@ALPHA.EDU",
                "phone": "+91 9988776655",
                "address": "456 New Campus Rd",
                "timezone": "UTC",
            },
        )
        self.assertEqual(s_put, 200)
        self.assertEqual(data_put["name"], "Alpha Academy International")
        self.assertEqual(data_put["email"], "office@alpha.edu")
        self.assertEqual(data_put["phone"], "+91 9988776655")
        self.assertEqual(data_put["address"], "456 New Campus Rd")
        self.assertEqual(data_put["timezone"], "UTC")
        self.assertEqual(data_put["status"], "APPROVED")
        self.assertEqual(data_put["slug"], "alpha-academy")

        db = self.SessionLocal()
        try:
            audit = db.query(AuditLog).filter(AuditLog.action == "INSTITUTE_PROFILE_UPDATED").first()
            self.assertIsNotNone(audit)
            self.assertEqual(audit.institute_id, self.inst_a_id)
        finally:
            db.close()

    def test_invalid_inputs_and_forbidden_fields_rejected(self):
        base = {
            "name": "Alpha Academy",
            "email": "contact@alpha.edu",
            "phone": "+91 9876543210",
            "address": "123 Alpha Road",
            "timezone": "Asia/Kolkata",
        }

        invalid_variants = [
            {**base, "name": "   "},
            {**base, "email": "not-an-email"},
            {**base, "phone": "abc"},
            {**base, "timezone": "Invalid/Timezone"},
            {**base, "status": "SUSPENDED"},
            {**base, "id": self.inst_b_id},
            {**base, "slug": "hijacked-slug"},
        ]
        for payload in invalid_variants:
            with self.subTest(payload=payload):
                s, _ = _request("PUT", "/api/v1/institute/profile", token=self.token_a, payload=payload)
                self.assertEqual(s, 422)

    def test_cross_institute_isolation_and_role_authorization(self):
        # Admin B sees and updates only Beta School; Alpha Academy remains unchanged
        s_b, data_b = _request("GET", "/api/v1/institute/profile", token=self.token_b)
        self.assertEqual(s_b, 200)
        self.assertEqual(data_b["id"], self.inst_b_id)

        _request(
            "PUT",
            "/api/v1/institute/profile",
            token=self.token_b,
            payload={
                "name": "Beta Updated",
                "email": "beta-updated@beta.edu",
                "timezone": "Asia/Kolkata",
            },
        )
        _, data_a = _request("GET", "/api/v1/institute/profile", token=self.token_a)
        self.assertEqual(data_a["name"], "Alpha Academy")

        # Teacher and Platform Super Admin are forbidden; unauthenticated 401
        for tok in (self.token_teacher_a, self.token_platform):
            s_get, _ = _request("GET", "/api/v1/institute/profile", token=tok)
            self.assertEqual(s_get, 403)
            s_put, _ = _request(
                "PUT",
                "/api/v1/institute/profile",
                token=tok,
                payload={"name": "Denied", "email": "x@y.com", "timezone": "UTC"},
            )
            self.assertEqual(s_put, 403)

        s_u, _ = _request("GET", "/api/v1/institute/profile")
        self.assertEqual(s_u, 401)


if __name__ == "__main__":
    unittest.main()
