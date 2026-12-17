import asyncio
import json
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine, inspect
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
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.device_sync import reset_device_sync_rate_limiter
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.device_attendance_ack import DeviceAttendanceAck
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student
from app.services.attendance_service import (
    compute_attendance_event_digest,
    get_post_commit_ack_timestamp,
    record_device_attendance_event,
)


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
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        response_status = 500
        response_chunks = []

        async def send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
            elif message["type"] == "http.response.body":
                response_chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string.encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(response_chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


class TestPhaseE539317AttendanceAckFoundation(unittest.TestCase):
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
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()

        with self.SessionLocal() as db:
            inst1 = Institute(
                name="Ack Institute 1",
                slug=f"ack-inst-1-{uuid.uuid4().hex[:6]}",
                email=f"ack1-{uuid.uuid4().hex[:6]}@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            inst2 = Institute(
                name="Ack Institute 2",
                slug=f"ack-inst-2-{uuid.uuid4().hex[:6]}",
                email=f"ack2-{uuid.uuid4().hex[:6]}@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            db.add_all([inst1, inst2])
            db.flush()
            self.inst1_id = inst1.id
            self.inst1_slug = inst1.slug
            self.inst2_id = inst2.id

            cls1 = Classroom(name="Class A", institute_id=inst1.id)
            cls2 = Classroom(name="Class B", institute_id=inst2.id)
            db.add_all([cls1, cls2])
            db.flush()

            sec1 = Section(name="Sec 1", class_id=cls1.id, institute_id=inst1.id)
            sec2 = Section(name="Sec 2", class_id=cls2.id, institute_id=inst2.id)
            db.add_all([sec1, sec2])
            db.flush()

            s1 = Student(
                name="Active Student",
                roll_number="S-001",
                class_id=cls1.id,
                section_id=sec1.id,
                institute_id=inst1.id,
                status="ACTIVE",
            )
            s2 = Student(
                name="Inactive Student",
                roll_number="S-002",
                class_id=cls1.id,
                section_id=sec1.id,
                institute_id=inst1.id,
                status="INACTIVE",
            )
            s3 = Student(
                name="Other Inst Student",
                roll_number="S-003",
                class_id=cls2.id,
                section_id=sec2.id,
                institute_id=inst2.id,
                status="ACTIVE",
            )
            db.add_all([s1, s2, s3])
            db.flush()
            self.student1_id = s1.id
            self.inactive_student_id = s2.id
            self.inst2_student_id = s3.id

            self.secret1, hash1 = generate_secure_token()
            self.secret2, hash2 = generate_secure_token()
            self.secret_inst2, hash3 = generate_secure_token()

            d1 = Device(
                institute_id=inst1.id,
                device_identifier=f"dev-1-{uuid.uuid4().hex[:8]}",
                device_name="Gate 1",
                status="ACTIVE",
                credential_hash=hash1,
                credential_version=1,
            )
            d2 = Device(
                institute_id=inst1.id,
                device_identifier=f"dev-2-{uuid.uuid4().hex[:8]}",
                device_name="Gate 2",
                status="ACTIVE",
                credential_hash=hash2,
                credential_version=1,
            )
            d3 = Device(
                institute_id=inst2.id,
                device_identifier=f"dev-3-{uuid.uuid4().hex[:8]}",
                device_name="Inst2 Gate",
                status="ACTIVE",
                credential_hash=hash3,
                credential_version=1,
            )
            db.add_all([d1, d2, d3])
            db.commit()
            self.dev1_id = d1.id
            self.dev1_ident = d1.device_identifier
            self.dev2_id = d2.id
            self.dev2_ident = d2.device_identifier
            self.dev3_id = d3.id
            self.dev3_ident = d3.device_identifier

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _get_device_token(self, institute_slug: str, identifier: str, secret: str) -> str:
        status_code, data = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": institute_slug,
                "device_identifier": identifier,
                "device_secret": secret,
            },
        )
        self.assertEqual(status_code, 200, data)
        return data["access_token"]

    def test_created_and_duplicate_retry_persist_durable_ack(self):
        now = datetime.now(timezone.utc) - timedelta(minutes=2)
        event_id = str(uuid.uuid4())
        with self.SessionLocal() as db:
            first = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=event_id,
                student_id=self.student1_id,
                device_event_time=now,
                confidence_score=0.91,
            )
            self.assertTrue(first["success"])
            self.assertEqual(first["outcome"], "CREATED")
            att_id = first["attendance_id"]
            self.assertIsNotNone(att_id)

            ack = (
                db.query(DeviceAttendanceAck)
                .filter(
                    DeviceAttendanceAck.institute_id == self.inst1_id,
                    DeviceAttendanceAck.client_event_id == event_id,
                )
                .one()
            )
            self.assertEqual(ack.outcome, "CREATED")
            self.assertEqual(ack.attendance_id, att_id)
            self.assertEqual(ack.device_id, self.dev1_id)
            self.assertEqual(ack.student_id, self.student1_id)

            retry = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=event_id,
                student_id=self.student1_id,
                device_event_time=now,
                confidence_score=0.91,
            )
            self.assertTrue(retry["success"])
            self.assertEqual(retry["outcome"], "DUPLICATE_EVENT")
            self.assertEqual(retry["attendance_id"], att_id)
            self.assertEqual(db.query(Attendance).count(), 1)
            self.assertEqual(db.query(DeviceAttendanceAck).count(), 1)

    def test_already_marked_today_persists_durable_ack_and_replays_idempotently(self):
        t1 = datetime.now(timezone.utc) - timedelta(minutes=10)
        t2 = datetime.now(timezone.utc) - timedelta(minutes=5)
        e1 = str(uuid.uuid4())
        e2 = str(uuid.uuid4())
        with self.SessionLocal() as db:
            res1 = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e1,
                student_id=self.student1_id,
                device_event_time=t1,
            )
            self.assertEqual(res1["outcome"], "CREATED")

            res2 = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e2,
                student_id=self.student1_id,
                device_event_time=t2,
            )
            self.assertFalse(res2["success"])
            self.assertEqual(res2["outcome"], "ALREADY_MARKED_TODAY")
            self.assertEqual(res2["attendance_id"], res1["attendance_id"])

            ack2 = (
                db.query(DeviceAttendanceAck)
                .filter(DeviceAttendanceAck.client_event_id == e2)
                .one()
            )
            self.assertEqual(ack2.outcome, "ALREADY_MARKED_TODAY")
            self.assertEqual(ack2.attendance_id, res1["attendance_id"])

            retry2 = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e2,
                student_id=self.student1_id,
                device_event_time=t2,
            )
            self.assertFalse(retry2["success"])
            self.assertEqual(retry2["outcome"], "ALREADY_MARKED_TODAY")
            self.assertEqual(retry2["attendance_id"], res1["attendance_id"])

    def test_invalid_student_and_invalid_timestamp_persist_durable_acks(self):
        now = datetime.now(timezone.utc)
        e_inactive = str(uuid.uuid4())
        e_missing = str(uuid.uuid4())
        e_old = str(uuid.uuid4())
        e_future = str(uuid.uuid4())

        with self.SessionLocal() as db:
            r_inactive = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e_inactive,
                student_id=self.inactive_student_id,
                device_event_time=now,
            )
            self.assertEqual(r_inactive["outcome"], "INVALID_STUDENT")

            r_missing = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e_missing,
                student_id=999999,
                device_event_time=now,
            )
            self.assertEqual(r_missing["outcome"], "INVALID_STUDENT")

            # Preserves 30-day offline age rejection
            r_old = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e_old,
                student_id=self.student1_id,
                device_event_time=now - timedelta(days=31),
            )
            self.assertEqual(r_old["outcome"], "INVALID_TIMESTAMP")

            r_future = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=e_future,
                student_id=self.student1_id,
                device_event_time=now + timedelta(minutes=10),
            )
            self.assertEqual(r_future["outcome"], "INVALID_TIMESTAMP")

            acks = {
                a.client_event_id: a
                for a in db.query(DeviceAttendanceAck).all()
            }
            self.assertEqual(acks[e_inactive].outcome, "INVALID_STUDENT")
            self.assertEqual(acks[e_missing].outcome, "INVALID_STUDENT")
            self.assertEqual(acks[e_old].outcome, "INVALID_TIMESTAMP")
            self.assertEqual(acks[e_future].outcome, "INVALID_TIMESTAMP")
            self.assertIsNone(acks[e_missing].attendance_id)

            # Retries replay deterministically
            self.assertEqual(
                record_device_attendance_event(
                    db,
                    institute_id=self.inst1_id,
                    device_id=self.dev1_id,
                    client_event_id=e_old,
                    student_id=self.student1_id,
                    device_event_time=now - timedelta(days=31),
                )["outcome"],
                "INVALID_TIMESTAMP",
            )

    def test_payload_mismatch_and_cross_device_collision_rejected_without_overwrite(self):
        now = datetime.now(timezone.utc) - timedelta(minutes=1)
        event_id = str(uuid.uuid4())
        with self.SessionLocal() as db:
            res = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=event_id,
                student_id=self.student1_id,
                device_event_time=now,
                confidence_score=0.90,
            )
            self.assertEqual(res["outcome"], "CREATED")
            original_ack = (
                db.query(DeviceAttendanceAck)
                .filter(DeviceAttendanceAck.client_event_id == event_id)
                .one()
            )
            orig_digest = original_ack.payload_digest

            # Different payload (different student_id) on same device -> EVENT_ID_PAYLOAD_MISMATCH
            mismatch_payload = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=event_id,
                student_id=self.inactive_student_id,
                device_event_time=now,
                confidence_score=0.90,
            )
            self.assertFalse(mismatch_payload["success"])
            self.assertEqual(mismatch_payload["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # Different payload (different timestamp) on same device -> EVENT_ID_PAYLOAD_MISMATCH
            mismatch_time = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=event_id,
                student_id=self.student1_id,
                device_event_time=now - timedelta(hours=1),
                confidence_score=0.90,
            )
            self.assertFalse(mismatch_time["success"])
            self.assertEqual(mismatch_time["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # Same payload from DIFFERENT device in same institute -> EVENT_ID_PAYLOAD_MISMATCH
            cross_device = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev2_id,
                client_event_id=event_id,
                student_id=self.student1_id,
                device_event_time=now,
                confidence_score=0.90,
            )
            self.assertFalse(cross_device["success"])
            self.assertEqual(cross_device["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # Original ack remains untouched
            db.refresh(original_ack)
            self.assertEqual(original_ack.device_id, self.dev1_id)
            self.assertEqual(original_ack.payload_digest, orig_digest)

    def test_cross_institute_client_event_id_isolation(self):
        now = datetime.now(timezone.utc) - timedelta(minutes=1)
        shared_event_id = str(uuid.uuid4())
        with self.SessionLocal() as db:
            r1 = record_device_attendance_event(
                db,
                institute_id=self.inst1_id,
                device_id=self.dev1_id,
                client_event_id=shared_event_id,
                student_id=self.student1_id,
                device_event_time=now,
            )
            r2 = record_device_attendance_event(
                db,
                institute_id=self.inst2_id,
                device_id=self.dev3_id,
                client_event_id=shared_event_id,
                student_id=self.inst2_student_id,
                device_event_time=now,
            )
            self.assertEqual(r1["outcome"], "CREATED")
            self.assertEqual(r2["outcome"], "CREATED")
            self.assertNotEqual(r1["attendance_id"], r2["attendance_id"])

    def test_canonical_digest_normalizes_timezones(self):
        utc_dt = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        ist_dt = utc_dt.astimezone(timezone(timedelta(hours=5, minutes=30)))
        d1 = compute_attendance_event_digest(
            institute_id=1,
            device_id=2,
            client_event_id="evt-tz",
            student_id=3,
            device_event_time=utc_dt,
            confidence_score=0.95,
        )
        d2 = compute_attendance_event_digest(
            institute_id=1,
            device_id=2,
            client_event_id="evt-tz",
            student_id=3,
            device_event_time=ist_dt,
            confidence_score=0.95,
        )
        self.assertEqual(d1, d2)

    def test_batch_endpoint_returns_post_commit_server_ack_at_utc_and_partial_batch(self):
        token = self._get_device_token(self.inst1_slug, self.dev1_ident, self.secret1)
        now = datetime.now(timezone.utc) - timedelta(minutes=2)
        e_valid = str(uuid.uuid4())
        e_bad_student = str(uuid.uuid4())
        e_bad_ts = str(uuid.uuid4())

        payload = {
            "events": [
                {
                    "client_event_id": e_valid,
                    "student_id": self.student1_id,
                    "device_event_time": now.isoformat(),
                    "confidence_score": 0.92,
                },
                {
                    "client_event_id": e_bad_student,
                    "student_id": 999999,
                    "device_event_time": now.isoformat(),
                    "confidence_score": 0.85,
                },
                {
                    "client_event_id": e_bad_ts,
                    "student_id": self.student1_id,
                    "device_event_time": (now - timedelta(days=31)).isoformat(),
                    "confidence_score": 0.88,
                },
            ]
        }

        status_code, body = _http_request(
            "POST",
            "/api/v1/device/attendance/batch",
            token=token,
            json_body=payload,
        )
        self.assertEqual(status_code, 200, body)
        self.assertIn("server_ack_at_utc", body)
        ack_ts = datetime.fromisoformat(body["server_ack_at_utc"].replace("Z", "+00:00"))
        self.assertIsNotNone(ack_ts.tzinfo)
        self.assertEqual(body["total_received"], 3)
        self.assertEqual(
            [r["outcome"] for r in body["results"]],
            ["CREATED", "INVALID_STUDENT", "INVALID_TIMESTAMP"],
        )

        # Simulated response-loss retry of entire batch
        status_retry, body_retry = _http_request(
            "POST",
            "/api/v1/device/attendance/batch",
            token=token,
            json_body=payload,
        )
        self.assertEqual(status_retry, 200, body_retry)
        self.assertIn("server_ack_at_utc", body_retry)
        self.assertEqual(
            [r["outcome"] for r in body_retry["results"]],
            ["DUPLICATE_EVENT", "INVALID_STUDENT", "INVALID_TIMESTAMP"],
        )

    def test_post_commit_ack_timestamp_fallback_on_clock_query_failure(self):
        with self.SessionLocal() as db:
            with patch.object(db, "get_bind", side_effect=RuntimeError("db clock boom")):
                ts = get_post_commit_ack_timestamp(db)
            self.assertIsNotNone(ts.tzinfo)
            self.assertEqual(ts.utcoffset(), timedelta(0))

    def test_alembic_migration_d7e2f4a9c1b0_upgrade_and_downgrade_isolated_sqlite(self):
        alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(BACKEND_DIR / "migrations")
        )
        script = ScriptDirectory.from_config(alembic_cfg)
        self.assertEqual(script.get_current_head(), "d7e2f4a9c1b0")
        rev = script.get_revision("d7e2f4a9c1b0")
        self.assertEqual(rev.down_revision, "c4d9e8a1b2f3")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "migration_test.db"
            sqlite_url = f"sqlite:///{db_path}"

            eng = create_engine(sqlite_url)
            tables_before = [
                t for t in Base.metadata.sorted_tables if t.name != "device_attendance_acks"
            ]
            Base.metadata.create_all(bind=eng, tables=tables_before)

            with eng.begin() as conn:
                mc = MigrationContext.configure(conn)
                with Operations.context(mc):
                    rev.module.upgrade()

            self.assertIn("device_attendance_acks", inspect(eng).get_table_names())

            with eng.begin() as conn:
                mc = MigrationContext.configure(conn)
                with Operations.context(mc):
                    rev.module.downgrade()

            self.assertNotIn("device_attendance_acks", inspect(eng).get_table_names())
            eng.dispose()


if __name__ == "__main__":
    unittest.main()
