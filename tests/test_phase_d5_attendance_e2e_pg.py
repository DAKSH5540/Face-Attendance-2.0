import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import app.main  # noqa: F401
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_db
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.user import User
from app.services import attendance_service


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


class PostgresAttendanceE2ETestCase(unittest.TestCase):
    """PostgreSQL-backed ASGI E2E tests for the multi-tenant attendance workflow.

    Uses ORM metadata inside an isolated per-run PostgreSQL schema on TEST_POSTGRES_URL.
    Note: Migration 2 cannot be replayed on an empty schema because it asserts legacy
    baseline row counts; therefore setUpClass verifies Migration 3 constraints/indexes
    via PostgreSQL system catalogs before running tests.
    """

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL E2E attendance tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e2e_att_{uuid.uuid4().hex[:8]}"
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

    def setUp(self):
        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

        # Clean tables in reverse dependency order for deterministic per-test isolation
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE attendance, face_embeddings, students, sections, classes, "
                    "devices, audit_logs, institute_invitations, email_verification_tokens, "
                    "institute_memberships, institutes, users RESTART IDENTITY CASCADE"
                )
            )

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
                    timezone="America/New_York", status="APPROVED",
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
                    id=4, name="Operator A", email="operatora@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=5, name="Viewer A", email="viewera@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
                User(
                    id=6, name="Admin B", email="adminb@example.invalid",
                    password_hash=pw, is_platform_super_admin=False, is_active=True, token_version=1,
                ),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(institute_id=1, user_id=2, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(institute_id=1, user_id=3, role="TEACHER", is_active=True),
                InstituteMembership(institute_id=1, user_id=4, role="ATTENDANCE_OPERATOR", is_active=True),
                InstituteMembership(institute_id=1, user_id=5, role="VIEWER", is_active=True),
                InstituteMembership(institute_id=2, user_id=6, role="INSTITUTE_ADMIN", is_active=True),
                Classroom(id=1, institute_id=1, name="Class 10"),
                Classroom(id=2, institute_id=2, name="Class 10"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Section(id=1, institute_id=1, name="A", class_id=1),
                Section(id=2, institute_id=2, name="A", class_id=2),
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
                    id=3, institute_id=2, roll_number="101", name="Charlie",
                    class_id=2, section_id=2, status="ACTIVE",
                ),
            ]
        )
        self.db.commit()

        # Advance sequences after explicit IDs
        with self.engine.begin() as conn:
            for tbl in ("institutes", "users", "classes", "sections", "students"):
                conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                    )
                )

        self.super_token = self._login("super@example.invalid")
        self.admin_a_token = self._login("admina@example.invalid")
        self.teacher_a_token = self._login("teachera@example.invalid")
        self.operator_a_token = self._login("operatora@example.invalid")
        self.viewer_a_token = self._login("viewera@example.invalid")
        self.admin_b_token = self._login("adminb@example.invalid")

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()

    def _login(self, email: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": "TestPass123!"},
        )
        self.assertEqual(st, 200, f"Login failed: {body}")
        return body["access_token"]

    def test_01_schema_constraints_and_indexes_match_migration_3(self):
        expected_fks = {
            "fk_sections_institute_class",
            "fk_students_institute_class",
            "fk_students_institute_class_section",
            "fk_face_embeddings_institute_student",
            "fk_attendance_institute_student",
            "fk_attendance_institute_device",
            "fk_attendance_institute_marked_by",
        }
        expected_indexes = {
            "uq_classes_institute_name",
            "uq_classes_institute_id_id",
            "uq_sections_institute_class_name",
            "uq_sections_institute_id_id",
            "uq_sections_institute_class_id",
            "uq_students_institute_roll_number",
            "uq_students_institute_id_id",
            "uq_face_embeddings_active_student",
            "ix_face_embeddings_active",
            "uq_attendance_institute_student_date",
            "uq_attendance_institute_client_event",
            "ix_attendance_institute_date",
        }

        with self.engine.connect() as conn:
            fk_rows = conn.execute(
                text(
                    "SELECT c.conname, c.convalidated "
                    "FROM pg_constraint c "
                    "JOIN pg_namespace n ON n.oid = c.connamespace "
                    "WHERE n.nspname = :schema AND c.conname = ANY(:names)"
                ),
                {"schema": self.test_schema, "names": list(expected_fks)},
            ).fetchall()
            found_fks = {r[0]: r[1] for r in fk_rows}
            self.assertEqual(set(found_fks.keys()), expected_fks)
            self.assertTrue(all(found_fks.values()))

            idx_rows = conn.execute(
                text(
                    "SELECT i.relname, ix.indisvalid, pg_get_indexdef(ix.indexrelid) "
                    "FROM pg_index ix "
                    "JOIN pg_class i ON i.oid = ix.indexrelid "
                    "JOIN pg_namespace n ON n.oid = i.relnamespace "
                    "WHERE n.nspname = :schema AND i.relname = ANY(:names)"
                ),
                {"schema": self.test_schema, "names": list(expected_indexes)},
            ).fetchall()
            found_idx = {r[0]: (r[1], r[2]) for r in idx_rows}
            self.assertEqual(set(found_idx.keys()), expected_indexes)
            self.assertTrue(all(v[0] for v in found_idx.values()))
            self.assertIn("WHERE (is_active = true)", found_idx["uq_face_embeddings_active_student"][1])

    def test_02_e2e_mark_duplicate_idempotency_auth_and_timezone(self):
        # F. Authorization
        st, _ = _http_request("POST", "/api/v1/attendance/mark", json_body={"student_id": 1})
        self.assertIn(st, (401, 403))
        st, _ = _http_request(
            "POST", "/api/v1/attendance/mark", token=self.super_token, json_body={"student_id": 1}
        )
        self.assertEqual(st, 403)
        st, _ = _http_request(
            "POST", "/api/v1/attendance/mark", token=self.viewer_a_token, json_body={"student_id": 1}
        )
        self.assertEqual(st, 403)
        st, _ = _http_request(
            "GET",
            "/api/v1/attendance/reports",
            query_string="date_from=2026-12-10&date_to=2026-12-11",
            token=self.operator_a_token,
        )
        self.assertEqual(st, 403)
        st, _ = _http_request(
            "POST",
            "/api/v1/attendance/mark",
            token=self.admin_a_token,
            json_body={"student_id": 1, "status": False},
        )
        self.assertEqual(st, 400)

        # G. Timezone boundary: 2026-12-10 20:00:00 UTC
        # Asia/Kolkata -> 2026-12-11; America/New_York -> 2026-12-10
        fixed_utc = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)

        class _FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_utc if tz is None else fixed_utc.astimezone(tz)

        with patch.object(attendance_service, "datetime", _FixedDateTime):
            # A. Successful mark with client_event_id
            st, created = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.teacher_a_token,
                json_body={"student_id": 1, "client_event_id": "pg-evt-1", "confidence_score": 0.94},
            )
            self.assertEqual(st, 201)
            self.assertEqual(created["outcome"], "CREATED")
            self.assertEqual(created["attendance_date"], "2026-12-11")

            self.db.expire_all()
            row = self.db.query(Attendance).filter(Attendance.id == created["attendance_id"]).first()
            self.assertEqual(row.institute_id, 1)
            self.assertEqual(row.marked_by_user_id, 3)
            self.assertIsNone(row.device_id)
            self.assertIsNotNone(row.check_in_time.tzinfo)
            self.assertEqual(row.check_in_time.utctimetuple()[:6], (2026, 12, 10, 20, 0, 0))

            # B. Duplicate daily without client_event_id
            st, dup_daily = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.operator_a_token,
                json_body={"student_id": 1},
            )
            self.assertEqual(st, 200)
            self.assertEqual(dup_daily["outcome"], "ALREADY_MARKED_TODAY")
            self.assertEqual(
                self.db.query(Attendance).filter(Attendance.institute_id == 1).count(), 1
            )

            # C. Idempotency: repeat event -> 200 DUPLICATE_EVENT; mismatch -> 409
            st, dup_evt = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.admin_a_token,
                json_body={"student_id": 1, "client_event_id": "pg-evt-1"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(dup_evt["outcome"], "DUPLICATE_EVENT")
            self.assertEqual(dup_evt["attendance_id"], created["attendance_id"])

            st, mismatch = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.admin_a_token,
                json_body={"student_id": 2, "client_event_id": "pg-evt-1"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

            # E. Inst B can reuse same client_event_id and gets America/New_York date
            st, inst_b = _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=self.admin_b_token,
                json_body={"student_id": 3, "client_event_id": "pg-evt-1"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(inst_b["attendance_date"], "2026-12-10")

            # D & E. Read endpoints and tenant isolation
            st, status_a = _http_request(
                "GET", "/api/v1/attendance/status/1", token=self.viewer_a_token
            )
            self.assertEqual(st, 200)
            self.assertTrue(status_a["marked"])

            st, _ = _http_request(
                "GET", "/api/v1/attendance/status/3", token=self.viewer_a_token
            )
            self.assertEqual(st, 404)

            st, list_a = _http_request(
                "GET",
                "/api/v1/attendance",
                query_string="attendance_date=2026-12-11&class_id=1&page=1&limit=10",
                token=self.viewer_a_token,
            )
            self.assertEqual(st, 200)
            self.assertEqual(list_a["total"], 1)
            self.assertEqual(list_a["items"][0]["student_id"], 1)

            st, _ = _http_request(
                "GET",
                "/api/v1/attendance",
                query_string="class_id=2",
                token=self.viewer_a_token,
            )
            self.assertEqual(st, 404)

            st, summary_a = _http_request(
                "GET", "/api/v1/attendance/summary/daily", token=self.viewer_a_token
            )
            self.assertEqual(st, 200)
            self.assertEqual(summary_a["total_active_students"], 2)
            self.assertEqual(summary_a["present_count"], 1)
            self.assertEqual(summary_a["absent_count"], 1)

            st, hist_a = _http_request(
                "GET", "/api/v1/attendance/students/1", token=self.viewer_a_token
            )
            self.assertEqual(st, 200)
            self.assertEqual(hist_a["total"], 1)

            st, rep_a = _http_request(
                "GET",
                "/api/v1/attendance/reports",
                query_string="date_from=2026-12-11&date_to=2026-12-11",
                token=self.viewer_a_token,
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(rep_a["items"]), 2)

    def test_03_service_idempotency_date_and_status_mismatch_and_pg_constraints(self):
        # Seed event on 2026-12-10 with status=True
        self.db.add(
            Attendance(
                institute_id=1,
                student_id=1,
                attendance_date=date(2026, 12, 10),
                status=True,
                client_event_id="svc-evt-1",
            )
        )
        self.db.commit()

        fixed_next_day = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)

        class _NextDayDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_next_day if tz is None else fixed_next_day.astimezone(tz)

        # Different attendance_date with same client_event_id -> EVENT_ID_PAYLOAD_MISMATCH
        with patch.object(attendance_service, "datetime", _NextDayDateTime):
            res_date_mismatch = attendance_service.mark_attendance_for_tenant(
                self.db, 1, 1, marked_by_user_id=2, client_event_id="svc-evt-1"
            )
        self.assertFalse(res_date_mismatch["success"])
        self.assertEqual(res_date_mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

        # Same date (2026-12-10) but different status=False -> EVENT_ID_PAYLOAD_MISMATCH
        fixed_same_day = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)

        class _SameDayDateTime:
            @classmethod
            def now(cls, tz=None):
                return fixed_same_day if tz is None else fixed_same_day.astimezone(tz)

        with patch.object(attendance_service, "datetime", _SameDayDateTime):
            res_status_mismatch = attendance_service.mark_attendance_for_tenant(
                self.db, 1, 1, marked_by_user_id=2, client_event_id="svc-evt-1", status_value=False
            )
        self.assertFalse(res_status_mismatch["success"])
        self.assertEqual(res_status_mismatch["outcome"], "EVENT_ID_PAYLOAD_MISMATCH")

        # H. Direct PostgreSQL unique & composite FK enforcement
        with self.engine.connect() as conn:
            for bad_sql, expected_code in (
                (
                    "INSERT INTO attendance (institute_id, student_id, attendance_date, status) "
                    "VALUES (1, 1, '2026-12-10', true)",
                    "23505",
                ),
                (
                    "INSERT INTO attendance (institute_id, student_id, attendance_date, status, client_event_id) "
                    "VALUES (1, 2, '2026-12-12', true, 'svc-evt-1')",
                    "23505",
                ),
                (
                    "INSERT INTO attendance (institute_id, student_id, attendance_date, status) "
                    "VALUES (1, 3, '2026-12-12', true)",
                    "23503",
                ),
            ):
                trans = conn.begin()
                try:
                    with self.assertRaises(IntegrityError) as ctx_err:
                        conn.execute(text(bad_sql))
                    self.assertEqual(getattr(ctx_err.exception.orig, "pgcode", None), expected_code)
                finally:
                    trans.rollback()

    def test_04_concurrent_http_mark_same_student_and_date(self):
        barrier = threading.Barrier(2)

        def _worker(token: str):
            barrier.wait(timeout=10)
            return _http_request(
                "POST",
                "/api/v1/attendance/mark",
                token=token,
                json_body={"student_id": 1},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_worker, self.admin_a_token)
            f2 = pool.submit(_worker, self.teacher_a_token)
            results = [f1.result(), f2.result()]

        statuses = sorted(st for st, _ in results)
        outcomes = sorted(body["outcome"] for _, body in results)
        self.assertEqual(statuses, [200, 201])
        self.assertEqual(outcomes, ["ALREADY_MARKED_TODAY", "CREATED"])

        self.db.expire_all()
        self.assertEqual(
            self.db.query(Attendance)
            .filter(Attendance.institute_id == 1, Attendance.student_id == 1)
            .count(),
            1,
        )
        # End the test-verification read transaction on self.db before checking pg_stat_activity
        self.db.rollback()

        # Verify no request/worker transaction was left idle in transaction
        with self.engine.connect() as conn:
            idle_in_tx = conn.execute(
                text(
                    "SELECT COUNT(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() "
                    "AND state = 'idle in transaction'"
                )
            ).scalar_one()
        self.assertEqual(idle_in_tx, 0)


if __name__ == "__main__":
    unittest.main()
