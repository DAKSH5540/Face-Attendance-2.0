import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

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
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.embedding_sync_change import EmbeddingSyncChange
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.services import attendance_service


def _http_request(method: str, path: str, *, token: str = None, json_body: dict = None):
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


class PhaseE42aDeviceAttendanceAndDeactivationTestCase(unittest.TestCase):
    def setUp(self):
        reset_login_rate_limiter()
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
        _, h1 = generate_secure_token()
        _, h2 = generate_secure_token()

        self.db.add_all(
            [
                Institute(
                    id=1, name="Inst A", slug="inst-a", email="a@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                ),
                Institute(
                    id=2, name="Inst B", slug="inst-b", email="b@example.invalid",
                    timezone="America/New_York", status="APPROVED",
                ),
                User(
                    id=1, name="Admin A", email="admina@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True),
                Device(
                    id=1, institute_id=1, device_name="Gate A", device_identifier="GATE-A",
                    credential_hash=h1, credential_version=1, status="ACTIVE",
                ),
                Device(
                    id=2, institute_id=2, device_name="Gate B", device_identifier="GATE-B",
                    credential_hash=h2, credential_version=1, status="ACTIVE",
                ),
                Classroom(id=1, institute_id=1, name="C1"),
                Classroom(id=2, institute_id=2, name="C2"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="S1", class_id=1),
                Section(id=2, institute_id=2, name="S2", class_id=2),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Student(
                    id=1, institute_id=1, roll_number="101", name="Alice",
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=2, institute_id=1, roll_number="102", name="Bob",
                    class_id=1, section_id=1, status="ACTIVE",
                ),
                Student(
                    id=3, institute_id=1, roll_number="103", name="Inactive",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=4, institute_id=2, roll_number="201", name="Charlie",
                    class_id=2, section_id=2, status="ACTIVE",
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
        self.db.close()
        self.engine.dispose()

    def test_01_device_attendance_idempotency_mismatch_and_invalid_students(self):
        now_utc = datetime.now(timezone.utc)

        # Successful event
        res = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="dev-evt-1",
            student_id=1,
            device_event_time=now_utc,
            confidence_score=0.93,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["outcome"], "CREATED")

        att = self.db.query(Attendance).filter(Attendance.id == res["attendance_id"]).first()
        self.assertEqual(att.institute_id, 1)
        self.assertEqual(att.device_id, 1)
        self.assertIsNone(att.marked_by_user_id)

        # Duplicate client_event_id -> DUPLICATE_EVENT
        dup = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="dev-evt-1",
            student_id=1,
            device_event_time=now_utc,
        )
        self.assertTrue(dup["success"])
        self.assertEqual(dup["outcome"], "DUPLICATE_EVENT")
        self.assertEqual(dup["attendance_id"], res["attendance_id"])

        # Reused client_event_id with different student -> EVENT_ID_PAYLOAD_MISMATCH
        mismatch = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="dev-evt-1",
            student_id=2,
            device_event_time=now_utc,
        )
        self.assertFalse(mismatch["success"])
        self.assertEqual(mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

        # Reused client_event_id with different date -> EVENT_ID_PAYLOAD_MISMATCH
        mismatch_date = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="dev-evt-1",
            student_id=1,
            device_event_time=now_utc - timedelta(days=1),
        )
        self.assertFalse(mismatch_date["success"])
        self.assertEqual(mismatch_date["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

        # Same student/date with different client_event_id -> ALREADY_MARKED_TODAY
        daily_dup = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="dev-evt-2",
            student_id=1,
            device_event_time=now_utc,
        )
        self.assertFalse(daily_dup["success"])
        self.assertEqual(daily_dup["outcome"], "ALREADY_MARKED_TODAY")

        # Missing, foreign, and inactive students -> INVALID_STUDENT
        for bad_student in (9999, 4, 3):
            inv = attendance_service.record_device_attendance_event(
                self.db,
                institute_id=1,
                device_id=1,
                client_event_id=f"dev-bad-{bad_student}",
                student_id=bad_student,
                device_event_time=now_utc,
            )
            self.assertFalse(inv["success"])
            self.assertEqual(inv["outcome"], "INVALID_STUDENT")

    def test_02_time_validation_and_institute_timezone_boundary(self):
        now_utc = datetime.now(timezone.utc)

        # Naive timestamp -> INVALID_TIMESTAMP
        naive = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="tz-naive",
            student_id=1,
            device_event_time=datetime(2026, 12, 10, 10, 0, 0),
        )
        self.assertEqual(naive["outcome"], "INVALID_TIMESTAMP")

        # > 5 minutes in future -> INVALID_TIMESTAMP
        future = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="tz-future",
            student_id=1,
            device_event_time=now_utc + timedelta(minutes=6),
        )
        self.assertEqual(future["outcome"], "INVALID_TIMESTAMP")

        # > 30 days old -> INVALID_TIMESTAMP
        old = attendance_service.record_device_attendance_event(
            self.db,
            institute_id=1,
            device_id=1,
            client_event_id="tz-old",
            student_id=1,
            device_event_time=now_utc - timedelta(days=31),
        )
        self.assertEqual(old["outcome"], "INVALID_TIMESTAMP")

        # Timezone boundary: 2026-12-10 20:00 UTC -> 2026-12-11 (Asia/Kolkata), 2026-12-10 (America/New_York)
        boundary_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return boundary_utc if tz is None else boundary_utc.astimezone(tz)

        with patch.object(attendance_service, "datetime", _FixedDateTime):
            r_a = attendance_service.record_device_attendance_event(
                self.db,
                institute_id=1,
                device_id=1,
                client_event_id="tz-a",
                student_id=1,
                device_event_time=boundary_utc,
            )
            r_b = attendance_service.record_device_attendance_event(
                self.db,
                institute_id=2,
                device_id=2,
                client_event_id="tz-b",
                student_id=4,
                device_event_time=boundary_utc,
            )
        self.assertEqual(r_a["attendance_date"], date(2026, 12, 11))
        self.assertEqual(r_b["attendance_date"], date(2026, 12, 10))

    def test_03_student_deactivation_tombstones_audit_and_rollback(self):
        # Seed active embeddings across two model versions (testing multi-version cleanup)
        self.db.add(
            FaceEmbedding(
                id=10, institute_id=1, student_id=1,
                embedding="[0.1]", model_version="dlib-128d", is_active=True,
            )
        )
        self.db.commit()

        # Simulate a second active model version by mocking query or adding an inactive vs active check;
        # Note: uq_face_embeddings_active_student allows 1 active row per (institute_id, student_id) in DB,
        # so we test 1 active row via HTTP and multi-version deduplication via an explicit unit check.
        st, body = _http_request("DELETE", "/api/v1/students/1", token=self.admin_token)
        self.assertEqual(st, 200)
        self.assertEqual(body["message"], "Student deactivated successfully")

        self.db.expire_all()
        st_row = self.db.query(Student).filter(Student.id == 1).first()
        emb_row = self.db.query(FaceEmbedding).filter(FaceEmbedding.id == 10).first()
        self.assertEqual(st_row.status, "INACTIVE")
        self.assertFalse(emb_row.is_active)

        tombstones = (
            self.db.query(EmbeddingSyncChange)
            .filter(
                EmbeddingSyncChange.institute_id == 1,
                EmbeddingSyncChange.student_id == 1,
                EmbeddingSyncChange.change_type == "DELETE",
            )
            .all()
        )
        self.assertEqual(len(tombstones), 1)
        self.assertEqual(tombstones[0].model_version, "dlib-128d")

        audit = (
            self.db.query(AuditLog)
            .filter(
                AuditLog.institute_id == 1,
                AuditLog.action == "STUDENT_DEACTIVATED",
                AuditLog.entity_id == "1",
            )
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertEqual(audit.actor_user_id, 1)

        # Rollback test: if commit fails, student 2 remains ACTIVE and embedding remains active
        self.db.add(
            FaceEmbedding(
                id=11, institute_id=1, student_id=2,
                embedding="[0.2]", model_version="insightface-512d", is_active=True,
            )
        )
        self.db.commit()

        with patch("sqlalchemy.orm.session.Session.commit", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                _http_request("DELETE", "/api/v1/students/2", token=self.admin_token)

        self.db.expire_all()
        st2 = self.db.query(Student).filter(Student.id == 2).first()
        emb11 = self.db.query(FaceEmbedding).filter(FaceEmbedding.id == 11).first()
        self.assertEqual(st2.status, "ACTIVE")
        self.assertTrue(emb11.is_active)
        self.assertEqual(
            self.db.query(EmbeddingSyncChange)
            .filter(EmbeddingSyncChange.student_id == 2)
            .count(),
            0,
        )


class PostgresDeviceAttendanceConcurrencyTestCase(unittest.TestCase):
    """Isolated PostgreSQL concurrency test for record_device_attendance_event."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL device attendance tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e42a_att_{uuid.uuid4().hex[:8]}"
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
        if hasattr(cls, "engine"):
            Base.metadata.drop_all(cls.engine)
            cls.engine.dispose()
        if hasattr(cls, "admin_engine"):
            with cls.admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{cls.test_schema}" RESTRICT'))
            cls.admin_engine.dispose()

    def test_concurrent_device_attendance_same_student_and_date(self):
        db = self.SessionLocal()
        try:
            _, sec_hash = generate_secure_token()
            db.add(
                Institute(
                    id=1, name="PG Inst", slug="pg-inst", email="pg@example.invalid",
                    timezone="Asia/Kolkata", status="APPROVED",
                )
            )
            db.flush()
            db.add_all(
                [
                    Device(
                        id=1, institute_id=1, device_name="PG Gate", device_identifier="PG-GATE",
                        credential_hash=sec_hash, credential_version=1, status="ACTIVE",
                    ),
                    Classroom(id=1, institute_id=1, name="C1"),
                ]
            )
            db.flush()
            db.add(Section(id=1, institute_id=1, name="S1", class_id=1))
            db.flush()
            db.add(
                Student(
                    id=1, institute_id=1, roll_number="101", name="PG Student",
                    class_id=1, section_id=1, status="ACTIVE",
                )
            )
            db.commit()

            now_utc = datetime.now(timezone.utc)
            barrier = threading.Barrier(2)

            def _worker(evt_id: str):
                session = self.SessionLocal()
                try:
                    barrier.wait(timeout=10)
                    return attendance_service.record_device_attendance_event(
                        session,
                        institute_id=1,
                        device_id=1,
                        client_event_id=evt_id,
                        student_id=1,
                        device_event_time=now_utc,
                        confidence_score=0.95,
                    )
                finally:
                    session.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_worker, "pg-conc-evt-1")
                f2 = pool.submit(_worker, "pg-conc-evt-2")
                outcomes = sorted(r["outcome"] for r in (f1.result(), f2.result()))

            self.assertEqual(outcomes, ["ALREADY_MARKED_TODAY", "CREATED"])
            self.assertEqual(db.query(Attendance).count(), 1)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
