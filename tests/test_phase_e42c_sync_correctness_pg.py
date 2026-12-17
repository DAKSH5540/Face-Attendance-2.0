import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.main  # noqa: F401
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.device_sync import reset_device_sync_rate_limiter
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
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


class _SyncClientSimulator:
    """Simulates a desktop client following the E.4.1.1 / E.4.2b sync protocol."""

    def __init__(self, device_token: str, model_version: str = "dlib-128d"):
        self.token = device_token
        self.model_version = model_version
        self.embeddings: dict[int, dict] = {}
        self.cursor: int = 0

    def full_resync(self, page_limit: int = 1, on_page_fetched=None) -> None:
        staged: dict[int, dict] = {}
        after_student_id = 0
        snapshot_cursor = None
        page_num = 0

        while True:
            qs = f"model_version={self.model_version}&limit={page_limit}&after_student_id={after_student_id}"
            if snapshot_cursor is not None:
                qs += f"&snapshot_cursor={snapshot_cursor}"
            st, body = _http_request(
                "GET", "/api/v1/device/embeddings/snapshot", query_string=qs, token=self.token
            )
            if st != 200:
                raise AssertionError(f"Snapshot failed ({st}): {body}")

            if snapshot_cursor is None:
                snapshot_cursor = body["snapshot_cursor"]

            for item in body["items"]:
                staged[item["student_id"]] = {
                    "embedding_id": item["embedding_id"],
                    "embedding": item["embedding"],
                }

            page_num += 1
            if on_page_fetched is not None:
                on_page_fetched(page_num)

            if not body["has_more"]:
                break
            after_student_id = body["next_after_student_id"]

        # Commit staged snapshot and immediately reconcile changes > snapshot_cursor
        self.embeddings = staged
        self.cursor = snapshot_cursor
        self.poll_changes(page_limit=page_limit)

    def poll_changes(self, page_limit: int = 10) -> bool:
        while True:
            qs = f"cursor={self.cursor}&model_version={self.model_version}&limit={page_limit}"
            st, body = _http_request(
                "GET", "/api/v1/device/embeddings/changes", query_string=qs, token=self.token
            )
            if st != 200:
                raise AssertionError(f"Changes failed ({st}): {body}")
            if body["resync_required"]:
                return False

            for chg in body["changes"]:
                sid = chg["student_id"]
                if chg["change_type"] == "UPSERT":
                    self.embeddings[sid] = {
                        "embedding_id": chg["embedding_id"],
                        "embedding": chg["embedding"],
                    }
                else:
                    self.embeddings.pop(sid, None)

            self.cursor = body["next_cursor"]
            if not body["has_more"]:
                return True


class PostgresSyncCorrectnessAuditTestCase(unittest.TestCase):
    """PostgreSQL correctness & concurrency audit tests for Phase E.4.2c."""

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL sync audit tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_e42c_sync_{uuid.uuid4().hex[:8]}"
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
        reset_device_auth_rate_limiter()
        reset_device_sync_rate_limiter()

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE attendance, face_embeddings, embedding_sync_changes, "
                    "students, sections, classes, devices, audit_logs, institute_invitations, "
                    "email_verification_tokens, institute_memberships, institutes, users "
                    "RESTART IDENTITY CASCADE"
                )
            )

        self.db = self.SessionLocal()
        pw = hash_password("TestPass123!")
        self.sec_a1, h_a1 = generate_secure_token()
        self.sec_a2, h_a2 = generate_secure_token()
        self.sec_b1, h_b1 = generate_secure_token()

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
                    id=1, institute_id=1, device_name="Gate A1", device_identifier="GATE-A1",
                    credential_hash=h_a1, credential_version=1, status="ACTIVE",
                ),
                Device(
                    id=2, institute_id=1, device_name="Gate A2", device_identifier="GATE-A2",
                    credential_hash=h_a2, credential_version=1, status="ACTIVE",
                ),
                Device(
                    id=3, institute_id=2, device_name="Gate B1", device_identifier="GATE-B1",
                    credential_hash=h_b1, credential_version=1, status="ACTIVE",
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
                Student(id=1, institute_id=1, roll_number="A1", name="S1", class_id=1, section_id=1, status="ACTIVE"),
                Student(id=2, institute_id=1, roll_number="A2", name="S2", class_id=1, section_id=1, status="ACTIVE"),
                Student(id=3, institute_id=1, roll_number="A3", name="S3", class_id=1, section_id=1, status="ACTIVE"),
                Student(id=4, institute_id=2, roll_number="B1", name="S4", class_id=2, section_id=2, status="ACTIVE"),
            ]
        )
        self.db.commit()

        with self.engine.begin() as conn:
            for tbl in ("institutes", "users", "devices", "classes", "sections", "students"):
                conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                    )
                )

        self.admin_a_token = self._human_login("admina@example.invalid")
        self.admin_b_token = self._human_login("adminb@example.invalid")
        self.dev_a1_token = self._device_login("inst-a", "GATE-A1", self.sec_a1)
        self.dev_a2_token = self._device_login("inst-a", "GATE-A2", self.sec_a2)
        self.dev_b1_token = self._device_login("inst-b", "GATE-B1", self.sec_b1)

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        self.db.close()

    def _human_login(self, email: str) -> str:
        st, body = _http_request(
            "POST", "/api/v1/auth/login", json_body={"email": email, "password": "TestPass123!"}
        )
        self.assertEqual(st, 200)
        return body["access_token"]

    def _device_login(self, slug: str, dev_id: str, secret: str) -> str:
        st, body = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={"institute_slug": slug, "device_identifier": dev_id, "device_secret": secret},
        )
        self.assertEqual(st, 200)
        return body["access_token"]

    def test_01_replacement_and_deletion_during_multipage_snapshot(self):
        for sid in (1, 2, 3):
            st, _ = _http_request(
                "POST",
                "/api/v1/face/register",
                token=self.admin_a_token,
                json_body={"student_id": sid, "embedding": f"[0.{sid}]", "image_count": 5},
            )
            self.assertEqual(st, 200)

        def mutate_mid_snapshot(page_num: int):
            if page_num == 1:
                # Replace student 1 (already fetched on page 1) and delete student 3 (not yet fetched)
                st_u, _ = _http_request(
                    "PUT",
                    "/api/v1/face/student/1",
                    token=self.admin_a_token,
                    json_body={"student_id": 1, "embedding": "[0.91]", "image_count": 5},
                )
                self.assertEqual(st_u, 200)
                st_d, _ = _http_request("DELETE", "/api/v1/students/3", token=self.admin_a_token)
                self.assertEqual(st_d, 200)

        client = _SyncClientSimulator(self.dev_a1_token)
        client.full_resync(page_limit=1, on_page_fetched=mutate_mid_snapshot)

        # Final client state must match authoritative DB state: {1: "[0.91]", 2: "[0.2]"} (3 deleted)
        self.assertEqual(
            {sid: v["embedding"] for sid, v in client.embeddings.items()},
            {1: "[0.91]", 2: "[0.2]"},
        )

    def test_02_delete_followed_by_upsert_and_interleaved_model_versions(self):
        # Register student 1, deactivate (DELETE), reactivate + re-register (UPSERT),
        # and interleave an insightface-512d change record in DB
        _http_request(
            "POST",
            "/api/v1/face/register",
            token=self.admin_a_token,
            json_body={"student_id": 1, "embedding": "[0.1]", "image_count": 5},
        )
        _http_request("DELETE", "/api/v1/students/1", token=self.admin_a_token)

        # Interleave a change for another model_version
        self.db.add(
            EmbeddingSyncChange(
                institute_id=1,
                student_id=2,
                change_type="UPSERT",
                model_version="insightface-512d",
                embedding_id=999,
            )
        )
        st_row = self.db.query(Student).filter(Student.id == 1).first()
        st_row.status = "ACTIVE"
        self.db.commit()

        _http_request(
            "PUT",
            "/api/v1/face/student/1",
            token=self.admin_a_token,
            json_body={"student_id": 1, "embedding": "[0.77]", "image_count": 5},
        )

        # Poll incrementally with limit=1; must not skip or loop infinitely
        client = _SyncClientSimulator(self.dev_a1_token)
        ok = client.poll_changes(page_limit=1)
        self.assertTrue(ok)
        self.assertEqual(
            {sid: v["embedding"] for sid, v in client.embeddings.items()},
            {1: "[0.77]"},
        )
        prev_cursor = client.cursor
        # Second poll returns empty and keeps cursor stable
        ok2 = client.poll_changes(page_limit=1)
        self.assertTrue(ok2)
        self.assertEqual(client.cursor, prev_cursor)

    def test_03_concurrent_multi_device_and_cross_institute_sync(self):
        for sid in (1, 2):
            _http_request(
                "POST",
                "/api/v1/face/register",
                token=self.admin_a_token,
                json_body={"student_id": sid, "embedding": f"[0.{sid}]", "image_count": 5},
            )
        _http_request(
            "POST",
            "/api/v1/face/register",
            token=self.admin_b_token,
            json_body={"student_id": 4, "embedding": "[0.4]", "image_count": 5},
        )

        c_a1 = _SyncClientSimulator(self.dev_a1_token)
        c_a2 = _SyncClientSimulator(self.dev_a2_token)
        c_b1 = _SyncClientSimulator(self.dev_b1_token)

        barrier = threading.Barrier(3)

        def _sync(c: _SyncClientSimulator):
            barrier.wait(timeout=10)
            c.full_resync(page_limit=1)
            return {sid: v["embedding"] for sid, v in c.embeddings.items()}

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa1 = pool.submit(_sync, c_a1)
            fa2 = pool.submit(_sync, c_a2)
            fb1 = pool.submit(_sync, c_b1)
            res_a1, res_a2, res_b1 = fa1.result(), fa2.result(), fb1.result()

        self.assertEqual(res_a1, {1: "[0.1]", 2: "[0.2]"})
        self.assertEqual(res_a2, {1: "[0.1]", 2: "[0.2]"})
        self.assertEqual(res_b1, {4: "[0.4]"})


if __name__ == "__main__":
    unittest.main()
