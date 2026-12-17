import asyncio
import json
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.device_sync import reset_device_sync_rate_limiter
from app.core.auth import create_access_token
from app.core.recovery import RecoveryStatus
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.device_attendance_ack import DeviceAttendanceAck
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student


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
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50001),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(response_chunks).decode("utf-8")
        return response_status, json.loads(raw) if raw else None

    return asyncio.run(_call())


def _active_recovery_state(
    generation: str,
    *,
    recovery_point_utc: datetime = None,
    replay_window_until_utc: datetime = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    rp = recovery_point_utc or (now - timedelta(hours=2))
    rw = replay_window_until_utc or (now + timedelta(hours=24))
    manifest = SimpleNamespace(
        schema_version=1,
        sequence_number=1,
        recovery_generation=generation,
        recovery_point_utc=rp,
        replay_window_until_utc=rw,
        created_at_utc=now,
        reason="PITR test",
        active=True,
        hmac_sha256="0" * 64,
        kid="test-kid",
    )
    return SimpleNamespace(status=RecoveryStatus.ACTIVE, manifest=manifest)


class TestStage1BackendReconcileAPI(unittest.TestCase):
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

        self.generation = str(uuid.uuid4())

        with self.SessionLocal() as db:
            inst1 = Institute(
                name="Reconcile Inst 1",
                slug="rec-inst-1",
                email="rec1@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            inst2 = Institute(
                name="Reconcile Inst 2",
                slug="rec-inst-2",
                email="rec2@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            db.add_all([inst1, inst2])
            db.flush()
            self.inst1_id = inst1.id
            self.inst2_id = inst2.id

            cls1 = Classroom(name="C1", institute_id=inst1.id)
            cls2 = Classroom(name="C2", institute_id=inst2.id)
            db.add_all([cls1, cls2])
            db.flush()

            sec1 = Section(name="S1", class_id=cls1.id, institute_id=inst1.id)
            sec2 = Section(name="S2", class_id=cls2.id, institute_id=inst2.id)
            db.add_all([sec1, sec2])
            db.flush()

            s1 = Student(
                name="Student 1",
                roll_number="R-1",
                class_id=cls1.id,
                section_id=sec1.id,
                institute_id=inst1.id,
                status="ACTIVE",
            )
            s2 = Student(
                name="Student 2",
                roll_number="R-2",
                class_id=cls1.id,
                section_id=sec1.id,
                institute_id=inst1.id,
                status="ACTIVE",
            )
            s_inactive = Student(
                name="Inactive",
                roll_number="R-3",
                class_id=cls1.id,
                section_id=sec1.id,
                institute_id=inst1.id,
                status="INACTIVE",
            )
            s_other = Student(
                name="Other Inst Student",
                roll_number="R-4",
                class_id=cls2.id,
                section_id=sec2.id,
                institute_id=inst2.id,
                status="ACTIVE",
            )
            db.add_all([s1, s2, s_inactive, s_other])
            db.flush()
            self.s1_id = s1.id
            self.s2_id = s2.id
            self.s_inactive_id = s_inactive.id
            self.s_other_id = s_other.id

            self.sec1, h1 = generate_secure_token()
            self.sec2, h2 = generate_secure_token()
            self.sec3, h3 = generate_secure_token()

            d1 = Device(
                institute_id=inst1.id,
                device_identifier="rec-dev-1",
                device_name="Gate 1",
                status="ACTIVE",
                credential_hash=h1,
                credential_version=1,
            )
            d2 = Device(
                institute_id=inst1.id,
                device_identifier="rec-dev-2",
                device_name="Gate 2",
                status="ACTIVE",
                credential_hash=h2,
                credential_version=1,
            )
            d3 = Device(
                institute_id=inst2.id,
                device_identifier="rec-dev-3",
                device_name="Gate 3",
                status="ACTIVE",
                credential_hash=h3,
                credential_version=1,
            )
            db.add_all([d1, d2, d3])
            db.commit()
            self.d1_id = d1.id
            self.d2_id = d2.id
            self.d3_id = d3.id

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _token(self, slug: str, ident: str, secret: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": slug,
                "device_identifier": ident,
                "device_secret": secret,
            },
        )
        self.assertEqual(st, 200, body)
        return body["access_token"]

    def test_auth_tenant_isolation_and_extra_fields_rejected(self):
        tok1 = self._token("rec-inst-1", "rec-dev-1", self.sec1)
        human_tok = create_access_token(
            subject="1", token_version=1, scope="tenant", institute_id=self.inst1_id
        )
        now_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state(self.generation),
        ):
            # Human JWT rejected
            st, _ = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=human_tok,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": str(uuid.uuid4()),
                            "student_id": self.s1_id,
                            "device_event_time": now_iso,
                        }
                    ],
                },
            )
            self.assertEqual(st, 401)

            # Untrusted institute_id / device_id in body rejected (extra="forbid")
            st_extra, _ = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "institute_id": self.inst2_id,
                    "events": [
                        {
                            "client_event_id": str(uuid.uuid4()),
                            "student_id": self.s1_id,
                            "device_event_time": now_iso,
                        }
                    ],
                },
            )
            self.assertEqual(st_extra, 422)

            # Device in inst1 cannot mark student in inst2
            st_iso, body_iso = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": str(uuid.uuid4()),
                            "student_id": self.s_other_id,
                            "device_event_time": now_iso,
                        }
                    ],
                },
            )
            self.assertEqual(st_iso, 200)
            self.assertEqual(body_iso["institute_id"], self.inst1_id)
            self.assertEqual(body_iso["device_id"], self.d1_id)
            self.assertEqual(body_iso["results"][0]["outcome"], "INVALID_STUDENT")
            self.assertTrue(body_iso["results"][0]["requires_admin_review"])

    def test_recovery_generation_and_window_validation(self):
        tok1 = self._token("rec-inst-1", "rec-dev-1", self.sec1)
        now_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        payload = {
            "recovery_generation": self.generation,
            "events": [
                {
                    "client_event_id": str(uuid.uuid4()),
                    "student_id": self.s1_id,
                    "device_event_time": now_iso,
                }
            ],
        }

        # No active recovery generation
        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=SimpleNamespace(status=RecoveryStatus.INACTIVE, manifest=None),
        ):
            st, _ = _http_request(
                "POST", "/api/v1/device/attendance/reconcile", token=tok1, json_body=payload
            )
            self.assertEqual(st, 409)

        # Wrong generation
        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state("different-generation-uuid"),
        ):
            st, _ = _http_request(
                "POST", "/api/v1/device/attendance/reconcile", token=tok1, json_body=payload
            )
            self.assertEqual(st, 409)

        # Expired replay window
        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state(
                self.generation,
                replay_window_until_utc=datetime.now(timezone.utc) - timedelta(seconds=1),
            ),
        ):
            st, _ = _http_request(
                "POST", "/api/v1/device/attendance/reconcile", token=tok1, json_body=payload
            )
            self.assertEqual(st, 409)

    def test_replay_outcomes_confidence_preservation_and_response_loss_retry(self):
        tok1 = self._token("rec-inst-1", "rec-dev-1", self.sec1)
        tok2 = self._token("rec-inst-1", "rec-dev-2", self.sec2)
        now = datetime.now(timezone.utc) - timedelta(minutes=10)
        e_ok = str(uuid.uuid4())
        e_same_day = str(uuid.uuid4())
        e_bad_stu = str(uuid.uuid4())
        e_old_ts = str(uuid.uuid4())

        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state(self.generation),
        ):
            # 1. Successful replay + invalid cases
            st, body = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": e_ok,
                            "student_id": self.s1_id,
                            "device_event_time": now.isoformat(),
                            "confidence_score": 0.94,
                        },
                        {
                            "client_event_id": e_same_day,
                            "student_id": self.s1_id,
                            "device_event_time": (now + timedelta(minutes=1)).isoformat(),
                            "confidence_score": 0.90,
                        },
                        {
                            "client_event_id": e_bad_stu,
                            "student_id": self.s_inactive_id,
                            "device_event_time": now.isoformat(),
                        },
                        {
                            "client_event_id": e_old_ts,
                            "student_id": self.s2_id,
                            "device_event_time": (now - timedelta(days=31)).isoformat(),
                        },
                    ],
                },
            )
            self.assertEqual(st, 200, body)
            self.assertEqual(body["recovery_generation"], self.generation)
            self.assertIn("server_ack_at_utc", body)
            self.assertEqual(
                [r["outcome"] for r in body["results"]],
                ["CREATED", "ALREADY_MARKED_TODAY", "INVALID_STUDENT", "INVALID_TIMESTAMP"],
            )
            self.assertEqual(
                [r["requires_admin_review"] for r in body["results"]],
                [False, True, True, True],
            )
            created_att_id = body["results"][0]["attendance_id"]

            # 2. Response-loss retry with changed confidence_score -> DUPLICATE_EVENT,
            #    original confidence_score (0.94) NOT overwritten
            st2, body2 = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": e_ok,
                            "student_id": self.s1_id,
                            "device_event_time": now.isoformat(),
                            "confidence_score": 0.51,
                        },
                    ],
                },
            )
            self.assertEqual(st2, 200)
            self.assertEqual(body2["results"][0]["outcome"], "DUPLICATE_EVENT")
            self.assertEqual(body2["results"][0]["attendance_id"], created_att_id)

            with self.SessionLocal() as db:
                att = db.query(Attendance).filter(Attendance.id == created_att_id).one()
                self.assertAlmostEqual(att.confidence_score, 0.94)
                audit = (
                    db.query(AuditLog)
                    .filter(AuditLog.action == "DEVICE_ATTENDANCE_RECONCILED")
                    .first()
                )
                self.assertIsNotNone(audit)
                self.assertEqual(audit.entity_id, self.generation)

            # 3. Modified identity payload (different timestamp) & cross-device collision -> mismatch
            st3, body3 = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": e_ok,
                            "student_id": self.s1_id,
                            "device_event_time": (now - timedelta(minutes=5)).isoformat(),
                        }
                    ],
                },
            )
            self.assertEqual(st3, 200)
            self.assertEqual(body3["results"][0]["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")
            self.assertTrue(body3["results"][0]["requires_admin_review"])

            st4, body4 = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok2,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": e_ok,
                            "student_id": self.s1_id,
                            "device_event_time": now.isoformat(),
                        }
                    ],
                },
            )
            self.assertEqual(st4, 200)
            self.assertEqual(body4["results"][0]["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

    def test_ack_backfill_when_identity_matches_and_conflict_when_not(self):
        tok1 = self._token("rec-inst-1", "rec-dev-1", self.sec1)
        event_time = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
        legacy_cid = str(uuid.uuid4())

        # Seed legacy Attendance row WITHOUT DeviceAttendanceAck
        with self.SessionLocal() as db:
            db.add(
                Attendance(
                    institute_id=self.inst1_id,
                    student_id=self.s1_id,
                    device_id=self.d1_id,
                    marked_by_user_id=None,
                    attendance_date=event_time.date(),
                    check_in_time=event_time,
                    status=True,
                    confidence_score=0.89,
                    client_event_id=legacy_cid,
                )
            )
            db.commit()

        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state(self.generation),
        ):
            # Mismatched timestamp must NOT backfill ack and must return EVENT_ID_PAYLOAD_MISMATCH
            st_bad, body_bad = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": legacy_cid,
                            "student_id": self.s1_id,
                            "device_event_time": (event_time + timedelta(minutes=2)).isoformat(),
                        }
                    ],
                },
            )
            self.assertEqual(st_bad, 200)
            self.assertEqual(body_bad["results"][0]["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            with self.SessionLocal() as db:
                self.assertEqual(
                    db.query(DeviceAttendanceAck)
                    .filter(DeviceAttendanceAck.client_event_id == legacy_cid)
                    .count(),
                    0,
                )

            # Matching identity backfills DeviceAttendanceAck and returns DUPLICATE_EVENT
            st_ok, body_ok = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": legacy_cid,
                            "student_id": self.s1_id,
                            "device_event_time": event_time.isoformat(),
                            "confidence_score": 0.77,
                        }
                    ],
                },
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(body_ok["results"][0]["outcome"], "DUPLICATE_EVENT")

            with self.SessionLocal() as db:
                ack = (
                    db.query(DeviceAttendanceAck)
                    .filter(DeviceAttendanceAck.client_event_id == legacy_cid)
                    .one()
                )
                self.assertEqual(ack.outcome, "CREATED")
                self.assertEqual(ack.device_id, self.d1_id)

    def test_revoked_device_rejected_on_reconcile(self):
        tok1 = self._token("rec-inst-1", "rec-dev-1", self.sec1)
        with self.SessionLocal() as db:
            dev = db.query(Device).filter(Device.id == self.d1_id).one()
            dev.status = "REVOKED"
            dev.revoked_at = datetime.now(timezone.utc)
            db.commit()

        with patch(
            "app.api.device_sync.evaluate_recovery_state",
            return_value=_active_recovery_state(self.generation),
        ):
            st, _ = _http_request(
                "POST",
                "/api/v1/device/attendance/reconcile",
                token=tok1,
                json_body={
                    "recovery_generation": self.generation,
                    "events": [
                        {
                            "client_event_id": str(uuid.uuid4()),
                            "student_id": self.s1_id,
                            "device_event_time": datetime.now(timezone.utc).isoformat(),
                        }
                    ],
                },
            )
            self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()
