import asyncio
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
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
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


def _http_get(path: str, *, query_string: str = "", token: str = None):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        async def receive():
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
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string.encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 50010),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestPlatformAuditLogs(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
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

        with self.SessionLocal() as db:
            inst1 = Institute(
                name="Alpha Institute",
                slug="alpha-inst",
                email="alpha@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            inst2 = Institute(
                name="Beta Institute",
                slug="beta-inst",
                email="beta@example.com",
                status="PENDING",
                timezone="UTC",
            )
            super_user = User(
                name="Platform Super",
                email="super@platform.edu",
                password_hash=hash_password("SuperPass123!"),
                is_active=True,
                is_platform_super_admin=True,
                requires_email_verification=False,
                token_version=1,
            )
            inst_admin = User(
                name="Alpha Admin",
                email="admin@alpha.edu",
                password_hash=hash_password("AdminPass123!"),
                is_active=True,
                is_platform_super_admin=False,
                requires_email_verification=False,
                token_version=1,
            )
            db.add_all([inst1, inst2, super_user, inst_admin])
            db.flush()

            db.add(
                InstituteMembership(
                    user_id=inst_admin.id,
                    institute_id=inst1.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                )
            )
            _, h1 = generate_secure_token()
            dev1 = Device(
                institute_id=inst1.id,
                device_identifier="alpha-kiosk-1",
                device_name="Alpha Gate",
                status="ACTIVE",
                credential_hash=h1,
                credential_version=1,
            )
            db.add(dev1)
            db.flush()

            now = datetime.now(timezone.utc)
            yesterday = now - timedelta(days=1)

            db.add_all(
                [
                    AuditLog(
                        institute_id=inst1.id,
                        actor_user_id=super_user.id,
                        action="INSTITUTE_APPROVED",
                        entity_type="institute",
                        entity_id=str(inst1.id),
                        details={"previous_status": "PENDING", "new_status": "APPROVED"},
                        created_at=yesterday,
                    ),
                    AuditLog(
                        institute_id=inst1.id,
                        actor_device_id=dev1.id,
                        action="DEVICE_ATTENDANCE_BATCH_SYNCED",
                        entity_type="attendance_batch",
                        entity_id=str(dev1.id),
                        details={"total_received": 3, "device_secret": "leak-me"},
                        created_at=now,
                    ),
                    AuditLog(
                        institute_id=inst2.id,
                        actor_user_id=super_user.id,
                        action="INSTITUTE_SUSPENDED",
                        entity_type="institute",
                        entity_id=str(inst2.id),
                        details={"reason": "Verification"},
                        created_at=now,
                    ),
                ]
            )
            db.commit()

            self.inst1_id = inst1.id
            self.inst2_id = inst2.id
            self.super_token = create_access_token(
                subject=str(super_user.id),
                token_version=1,
                scope=TOKEN_SCOPE_PLATFORM,
            )
            self.admin_token = create_access_token(
                subject=str(inst_admin.id),
                token_version=1,
                scope=TOKEN_SCOPE_TENANT,
                institute_id=inst1.id,
            )

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_institute_admin_cannot_access_platform_audit_logs(self):
        st, _ = _http_get("/api/v1/platform/audit-logs", token=self.admin_token)
        self.assertEqual(st, 403)

    def test_platform_super_admin_retrieval_pagination_filters_and_redaction(self):
        # Full list + redaction check
        st, body = _http_get("/api/v1/platform/audit-logs", token=self.super_token)
        self.assertEqual(st, 200)
        self.assertEqual(body["total"], 3)
        self.assertEqual(len(body["items"]), 3)

        device_log = next(
            i for i in body["items"] if i["action"] == "DEVICE_ATTENDANCE_BATCH_SYNCED"
        )
        self.assertEqual(device_log["actor_device_identifier"], "alpha-kiosk-1")
        self.assertEqual(device_log["institute_name"], "Alpha Institute")
        self.assertEqual(device_log["details"]["device_secret"], "[REDACTED]")

        # Filter by actor_type=device
        st_dev, body_dev = _http_get(
            "/api/v1/platform/audit-logs",
            query_string="actor_type=device",
            token=self.super_token,
        )
        self.assertEqual(st_dev, 200)
        self.assertEqual(body_dev["total"], 1)
        self.assertEqual(body_dev["items"][0]["action"], "DEVICE_ATTENDANCE_BATCH_SYNCED")

        # Filter by institute_id and action
        st_inst, body_inst = _http_get(
            "/api/v1/platform/audit-logs",
            query_string=f"institute_id={self.inst2_id}&action=SUSPENDED",
            token=self.super_token,
        )
        self.assertEqual(st_inst, 200)
        self.assertEqual(body_inst["total"], 1)
        self.assertEqual(body_inst["items"][0]["institute_name"], "Beta Institute")

        # Pagination
        st_p1, body_p1 = _http_get(
            "/api/v1/platform/audit-logs",
            query_string="page=1&limit=2",
            token=self.super_token,
        )
        self.assertEqual(st_p1, 200)
        self.assertEqual(body_p1["total"], 3)
        self.assertEqual(len(body_p1["items"]), 2)

        st_p2, body_p2 = _http_get(
            "/api/v1/platform/audit-logs",
            query_string="page=2&limit=2",
            token=self.super_token,
        )
        self.assertEqual(st_p2, 200)
        self.assertEqual(len(body_p2["items"]), 1)

        # Invalid date range -> 400
        st_bad, _ = _http_get(
            "/api/v1/platform/audit-logs",
            query_string="date_from=2026-12-12&date_to=2026-12-10",
            token=self.super_token,
        )
        self.assertEqual(st_bad, 400)


if __name__ == "__main__":
    unittest.main()
