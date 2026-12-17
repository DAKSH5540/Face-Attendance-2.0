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
from app.api.device_sync import reset_device_sync_rate_limiter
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


class PhaseE42bDeviceSyncAPITestCase(unittest.TestCase):
    def setUp(self):
        reset_login_rate_limiter()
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
        self.db = self.SessionLocal()
        pw = hash_password("TestPass123!")
        self.sec_a, hash_a = generate_secure_token()
        self.sec_b, hash_b = generate_secure_token()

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
                User(
                    id=2, name="Admin B", email="adminb@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=1, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(institute_id=2, user_id=2, role="INSTITUTE_ADMIN", is_active=True),
                Device(
                    id=1, institute_id=1, device_name="Gate A", device_identifier="GATE-A",
                    credential_hash=hash_a, credential_version=1, status="ACTIVE",
                ),
                Device(
                    id=2, institute_id=2, device_name="Gate B", device_identifier="GATE-B",
                    credential_hash=hash_b, credential_version=1, status="ACTIVE",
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
                    id=3, institute_id=1, roll_number="103", name="Inactive A",
                    class_id=1, section_id=1, status="INACTIVE",
                ),
                Student(
                    id=4, institute_id=2, roll_number="201", name="Charlie",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
            ]
        )
        self.db.commit()

        self.admin_a_token = self._human_login("admina@example.invalid")
        self.device_a_token = self._device_login("inst-a", "GATE-A", self.sec_a)
        self.device_b_token = self._device_login("inst-b", "GATE-B", self.sec_b)

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()
        self.db.close()
        self.engine.dispose()

    def _human_login(self, email: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": "TestPass123!"},
        )
        self.assertEqual(st, 200)
        return body["access_token"]

    def _device_login(self, slug: str, dev_id: str, secret: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": slug,
                "device_identifier": dev_id,
                "device_secret": secret,
            },
        )
        self.assertEqual(st, 200)
        return body["access_token"]

    def test_01_auth_and_batch_validation(self):
        # Unauthenticated & human JWT rejected on all 3 sync endpoints
        for method, path in (
            ("POST", "/api/v1/device/attendance/batch"),
            ("GET", "/api/v1/device/embeddings/snapshot"),
            ("GET", "/api/v1/device/embeddings/changes"),
        ):
            st_unauth, _ = _http_request(method, path)
            self.assertIn(st_unauth, (401, 403))
            st_human, _ = _http_request(method, path, token=self.admin_a_token)
            self.assertEqual(st_human, 401)

        # Empty batch & oversized batch (> 100) rejected
        st_empty, _ = _http_request(
            "POST",
            "/api/v1/device/attendance/batch",
            token=self.device_a_token,
            json_body={"events": []},
        )
        self.assertEqual(st_empty, 422)

        now_iso = datetime.now(timezone.utc).isoformat()
        oversized = [
            {"client_event_id": f"e-{i}", "student_id": 1, "device_event_time": now_iso}
            for i in range(101)
        ]
        st_over, _ = _http_request(
            "POST",
            "/api/v1/device/attendance/batch",
            token=self.device_a_token,
            json_body={"events": oversized},
        )
        self.assertEqual(st_over, 422)

        # Client-supplied institute_id / device_id / attendance_date rejected
        for bad_field in ("institute_id", "device_id", "attendance_date"):
            st_bad, _ = _http_request(
                "POST",
                "/api/v1/device/attendance/batch",
                token=self.device_a_token,
                json_body={
                    "events": [
                        {
                            "client_event_id": "bad-1",
                            "student_id": 1,
                            "device_event_time": now_iso,
                            bad_field: 99,
                        }
                    ]
                },
            )
            self.assertEqual(st_bad, 422)

    def test_02_batch_partial_success_idempotency_mismatch_and_timestamps(self):
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        future_iso = (now_utc + timedelta(minutes=10)).isoformat()
        expired_iso = (now_utc - timedelta(days=31)).isoformat()

        # Mixed batch: valid student 1, duplicate event for student 1, mismatch event for student 2,
        # already-marked student 1 with new event ID, foreign student 4, inactive student 3,
        # future timestamp, expired timestamp
        st, resp = _http_request(
            "POST",
            "/api/v1/device/attendance/batch",
            token=self.device_a_token,
            json_body={
                "events": [
                    {
                        "client_event_id": "evt-1",
                        "student_id": 1,
                        "device_event_time": now_iso,
                        "confidence_score": 0.91,
                    },
                    {
                        "client_event_id": "evt-1",
                        "student_id": 1,
                        "device_event_time": now_iso,
                    },
                    {
                        "client_event_id": "evt-1",
                        "student_id": 2,
                        "device_event_time": now_iso,
                    },
                    {
                        "client_event_id": "evt-2",
                        "student_id": 1,
                        "device_event_time": now_iso,
                    },
                    {
                        "client_event_id": "evt-foreign",
                        "student_id": 4,
                        "device_event_time": now_iso,
                    },
                    {
                        "client_event_id": "evt-inactive",
                        "student_id": 3,
                        "device_event_time": now_iso,
                    },
                    {
                        "client_event_id": "evt-future",
                        "student_id": 2,
                        "device_event_time": future_iso,
                    },
                    {
                        "client_event_id": "evt-expired",
                        "student_id": 2,
                        "device_event_time": expired_iso,
                    },
                    {
                        "client_event_id": "evt-valid-2",
                        "student_id": 2,
                        "device_event_time": now_iso,
                    },
                ]
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(resp["device_id"], 1)
        self.assertEqual(resp["institute_id"], 1)
        self.assertEqual(resp["total_received"], 9)

        outcomes = [r["outcome"] for r in resp["results"]]
        self.assertEqual(
            outcomes,
            [
                "CREATED",
                "DUPLICATE_EVENT",
                "EVENT_ID_PAYLOAD_MISMATCH",
                "ALREADY_MARKED_TODAY",
                "INVALID_STUDENT",
                "INVALID_STUDENT",
                "INVALID_TIMESTAMP",
                "INVALID_TIMESTAMP",
                "CREATED",
            ],
        )

        # Verify persisted rows have device_id=1, institute_id=1, marked_by_user_id=None
        rows = self.db.query(Attendance).order_by(Attendance.id.asc()).all()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.device_id == 1 and r.institute_id == 1 and r.marked_by_user_id is None for r in rows))

        # Audit log recorded for batch without biometrics
        audit = (
            self.db.query(AuditLog)
            .filter(AuditLog.action == "DEVICE_ATTENDANCE_BATCH_SYNCED", AuditLog.actor_device_id == 1)
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertEqual(audit.details["total_received"], 9)

    def test_03_embeddings_snapshot_changes_watermark_and_model_version(self):
        # Register embeddings for Inst A students 1 and 2, and Inst B student 4
        for sid, tok in ((1, self.admin_a_token), (2, self.admin_a_token)):
            st_r, _ = _http_request(
                "POST",
                "/api/v1/face/register",
                token=tok,
                json_body={"student_id": sid, "embedding": json.dumps([0.1 * sid] * 128), "image_count": 5},
            )
            self.assertEqual(st_r, 200)

        admin_b_token = self._human_login("adminb@example.invalid")
        st_rb, _ = _http_request(
            "POST",
            "/api/v1/face/register",
            token=admin_b_token,
            json_body={"student_id": 4, "embedding": json.dumps([0.4] * 128), "image_count": 5},
        )
        self.assertEqual(st_rb, 200)

        # Unsupported model version -> 400
        st_bad_mv, _ = _http_request(
            "GET",
            "/api/v1/device/embeddings/snapshot",
            query_string="model_version=unknown-v9",
            token=self.device_a_token,
        )
        self.assertEqual(st_bad_mv, 400)

        # Paginated snapshot (limit=1) for Inst A
        st_p1, p1 = _http_request(
            "GET",
            "/api/v1/device/embeddings/snapshot",
            query_string="limit=1&model_version=dlib-128d",
            token=self.device_a_token,
        )
        self.assertEqual(st_p1, 200)
        self.assertTrue(p1["has_more"])
        self.assertEqual([i["student_id"] for i in p1["items"]], [1])
        self.assertNotIn("image_path", json.dumps(p1))
        snap_cursor = p1["snapshot_cursor"]

        st_p2, p2 = _http_request(
            "GET",
            "/api/v1/device/embeddings/snapshot",
            query_string=f"limit=1&after_student_id={p1['next_after_student_id']}&snapshot_cursor={snap_cursor}",
            token=self.device_a_token,
        )
        self.assertEqual(st_p2, 200)
        self.assertFalse(p2["has_more"])
        self.assertEqual([i["student_id"] for i in p2["items"]], [2])
        self.assertEqual(p2["snapshot_cursor"], snap_cursor)

        # Re-register student 1 (UPSERT) and deactivate student 2 (DELETE tombstone)
        st_upd, _ = _http_request(
            "PUT",
            "/api/v1/face/student/1",
            token=self.admin_a_token,
            json_body={"student_id": 1, "embedding": json.dumps([0.99] * 128), "image_count": 5},
        )
        self.assertEqual(st_upd, 200)
        st_del, _ = _http_request("DELETE", "/api/v1/students/2", token=self.admin_a_token)
        self.assertEqual(st_del, 200)

        # Incremental changes from snap_cursor deliver UPSERT(1) and DELETE(2), never Inst B student 4
        st_chg, chg = _http_request(
            "GET",
            "/api/v1/device/embeddings/changes",
            query_string=f"cursor={snap_cursor}&model_version=dlib-128d",
            token=self.device_a_token,
        )
        self.assertEqual(st_chg, 200)
        self.assertFalse(chg["resync_required"])
        self.assertEqual([(c["change_type"], c["student_id"]) for c in chg["changes"]], [("UPSERT", 1), ("DELETE", 2)])
        self.assertEqual(chg["changes"][0]["embedding"], json.dumps([0.99] * 128))
        self.assertIsNone(chg["changes"][1]["embedding"])

        # Cursor below watermark -> resync_required=True
        inst_a = self.db.query(Institute).filter(Institute.id == 1).first()
        inst_a.embedding_retention_watermark = chg["next_cursor"]
        self.db.commit()

        st_stale, stale = _http_request(
            "GET",
            "/api/v1/device/embeddings/changes",
            query_string=f"cursor={snap_cursor}&model_version=dlib-128d",
            token=self.device_a_token,
        )
        self.assertEqual(st_stale, 200)
        self.assertTrue(stale["resync_required"])
        self.assertEqual(stale["changes"], [])


class PostgresDeviceSyncConcurrencyTestCase(unittest.TestCase):
    """Isolated PostgreSQL concurrency tests for batch uploads & embedding sync locking."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL device sync tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e42b_sync_{uuid.uuid4().hex[:8]}"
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

    def test_pg_concurrent_batch_and_snapshot_changes_consistency(self):
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()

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
            sec, sec_hash = generate_secure_token()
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

            with self.engine.begin() as conn:
                for tbl in ("institutes", "users", "devices", "classes", "sections", "students"):
                    conn.execute(
                        text(
                            f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                        )
                    )

            _, h_body = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "pgadmin@example.invalid", "password": "TestPass123!"},
            )
            admin_token = h_body["access_token"]
            _, d_body = _http_request(
                "POST",
                "/api/v1/device/auth/token",
                json_body={
                    "institute_slug": "pg-inst",
                    "device_identifier": "PG-GATE",
                    "device_secret": sec,
                },
            )
            dev_token = d_body["access_token"]

            # 1. Concurrent attendance batch uploads for the same student/date
            now_iso = datetime.now(timezone.utc).isoformat()
            barrier = threading.Barrier(2)

            def _batch_worker(evt_id: str):
                barrier.wait(timeout=10)
                return _http_request(
                    "POST",
                    "/api/v1/device/attendance/batch",
                    token=dev_token,
                    json_body={
                        "events": [
                            {
                                "client_event_id": evt_id,
                                "student_id": 1,
                                "device_event_time": now_iso,
                            }
                        ]
                    },
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_batch_worker, "pg-b-1")
                f2 = pool.submit(_batch_worker, "pg-b-2")
                r1, r2 = f1.result(), f2.result()

            self.assertEqual((r1[0], r2[0]), (200, 200))
            outcomes = sorted([r1[1]["results"][0]["outcome"], r2[1]["results"][0]["outcome"]])
            self.assertEqual(outcomes, ["ALREADY_MARKED_TODAY", "CREATED"])
            self.assertEqual(db.query(Attendance).count(), 1)

            # 2. Concurrent face registration + snapshot retrieval under advisory lock 1001
            barrier2 = threading.Barrier(2)

            def _reg_worker():
                barrier2.wait(timeout=10)
                return _http_request(
                    "POST",
                    "/api/v1/face/register",
                    token=admin_token,
                    json_body={"student_id": 1, "embedding": json.dumps([0.55] * 128), "image_count": 5},
                )

            def _snap_worker():
                barrier2.wait(timeout=10)
                return _http_request(
                    "GET",
                    "/api/v1/device/embeddings/snapshot",
                    token=dev_token,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                fr = pool.submit(_reg_worker)
                fs = pool.submit(_snap_worker)
                reg_st, _ = fr.result()
                snap_st, snap_body = fs.result()

            self.assertEqual(reg_st, 200)
            self.assertEqual(snap_st, 200)
            # Reconcile incremental changes from snapshot_cursor: final state must include student 1
            _, chg_body = _http_request(
                "GET",
                "/api/v1/device/embeddings/changes",
                query_string=f"cursor={snap_body['snapshot_cursor']}",
                token=dev_token,
            )
            final_map = {item["student_id"]: item["embedding"] for item in snap_body["items"]}
            for c in chg_body["changes"]:
                if c["change_type"] == "UPSERT":
                    final_map[c["student_id"]] = c["embedding"]
                else:
                    final_map.pop(c["student_id"], None)
            self.assertEqual(final_map, {1: "[0.55]"})
        finally:
            app.main.app.dependency_overrides.clear()
            db.close()


if __name__ == "__main__":
    unittest.main()
