import asyncio
import json
import os
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.main  # noqa: E402
from app.api.device_sync import reset_device_sync_rate_limiter  # noqa: E402
from app.core.auth import create_device_access_token  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.core.tokens import hash_token  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.models.classroom import Classroom  # noqa: E402
from app.models.device import Device  # noqa: E402
from app.models.embedding_sync_change import EmbeddingSyncChange  # noqa: E402
from app.models.face_embedding import FaceEmbedding  # noqa: E402
from app.models.institute import Institute  # noqa: E402
from app.models.institute_membership import InstituteMembership  # noqa: E402
from app.models.section import Section  # noqa: E402
from app.models.student import Student  # noqa: E402
from app.models.student_sync_change import StudentSyncChange  # noqa: E402
from app.models.user import User  # noqa: E402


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


class TestPhaseE52d42StudentMetadataSyncPG(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping Phase E.5.2d.4.2 PostgreSQL tests."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_meta_sync_{uuid.uuid4().hex[:8]}"
        cls.admin_engine = create_engine(cls.pg_url)
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.test_schema}"'))

        cls.engine = create_engine(
            cls.pg_url,
            connect_args={"options": f"-csearch_path={cls.test_schema}"},
        )
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(cls.engine)

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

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
        reset_device_sync_rate_limiter()

    def _seed_tenant(self, suffix: str) -> dict:
        slug = f"meta-{suffix}-{uuid.uuid4().hex[:6]}"
        email = f"admin-{suffix}-{uuid.uuid4().hex[:6]}@example.com"
        password = "AdminPassword!123"
        db = self.SessionLocal()
        try:
            inst = Institute(
                name=f"Institute {suffix}",
                slug=slug,
                email=f"contact-{slug}@example.com",
                timezone="Asia/Kolkata",
                status="APPROVED",
            )
            db.add(inst)
            db.flush()

            user = User(
                name=f"Admin {suffix}",
                email=email,
                password_hash=hash_password(password),
                is_platform_super_admin=False,
                is_active=True,
                requires_email_verification=False,
                email_verified_at=datetime.now(timezone.utc),
                token_version=1,
            )
            db.add(user)
            db.flush()

            db.add(
                InstituteMembership(
                    institute_id=inst.id,
                    user_id=user.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                )
            )
            device = Device(
                institute_id=inst.id,
                device_name=f"Cam {suffix}",
                device_identifier=f"cam-{suffix}-{uuid.uuid4().hex[:4]}",
                credential_hash=hash_token("dev-secret-123"),
                credential_version=1,
                status="ACTIVE",
                created_by=user.id,
            )
            db.add(device)
            db.flush()

            cls_a = Classroom(institute_id=inst.id, name="Class 10")
            cls_b = Classroom(institute_id=inst.id, name="Class 12")
            db.add_all([cls_a, cls_b])
            db.flush()

            sec_a = Section(institute_id=inst.id, class_id=cls_a.id, name="A")
            sec_b = Section(institute_id=inst.id, class_id=cls_b.id, name="B")
            db.add_all([sec_a, sec_b])
            db.commit()

            inst_id = inst.id
            dev_id = device.id
            cls_a_id, cls_b_id = cls_a.id, cls_b.id
            sec_a_id, sec_b_id = sec_a.id, sec_b.id
        finally:
            db.close()

        st, login_body = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": email, "password": password},
        )
        self.assertEqual(st, 200, login_body)
        return {
            "institute_id": inst_id,
            "admin_token": login_body["access_token"],
            "device_id": dev_id,
            "device_token": create_device_access_token(
                device_id=dev_id,
                institute_id=inst_id,
                credential_version=1,
            ),
            "class_a_id": cls_a_id,
            "section_a_id": sec_a_id,
            "class_b_id": cls_b_id,
            "section_b_id": sec_b_id,
        }

    def test_01_create_update_deactivate_and_parent_exclusion(self):
        t = self._seed_tenant("t1")

        # 1. Create student with parent PII -> emits UPSERT
        st, stu1 = _http_request(
            "POST",
            "/api/v1/students",
            token=t["admin_token"],
            json_body={
                "name": "Aarav Sharma",
                "roll_number": "R-01",
                "class_id": t["class_a_id"],
                "section_id": t["section_a_id"],
                "parent_name": "Rajesh Sharma",
                "parent_phone": "9999988888",
            },
        )
        self.assertEqual(st, 201, stu1)
        s1_id = stu1["id"]

        # Create student 2 WITHOUT embeddings
        st, stu2 = _http_request(
            "POST",
            "/api/v1/students",
            token=t["admin_token"],
            json_body={
                "name": "Meera Nair",
                "roll_number": "R-02",
                "class_id": t["class_a_id"],
                "section_id": t["section_a_id"],
                "parent_name": "Suresh Nair",
                "parent_phone": "8888877777",
            },
        )
        self.assertEqual(st, 201, stu2)
        s2_id = stu2["id"]

        # Register face embedding for student 1 only
        st, _ = _http_request(
            "POST",
            "/api/v1/face/register",
            token=t["admin_token"],
            json_body={
                "student_id": s1_id,
                "embedding": json.dumps([0.1] * 128),
                "image_count": 5,
            },
        )
        self.assertEqual(st, 200)

        # Snapshot returns both active students, excludes parent PII
        st, snap = _http_request(
            "GET",
            "/api/v1/device/students/snapshot",
            token=t["device_token"],
        )
        self.assertEqual(st, 200, snap)
        self.assertEqual(snap["institute_id"], t["institute_id"])
        self.assertEqual(len(snap["items"]), 2)
        self.assertEqual(snap["items"][0]["student_name"], "Aarav Sharma")
        self.assertEqual(snap["items"][0]["class_name"], "Class 10")
        self.assertEqual(snap["items"][0]["section_name"], "A")
        raw_snap = json.dumps(snap)
        self.assertNotIn("parent_name", raw_snap)
        self.assertNotIn("parent_phone", raw_snap)
        self.assertNotIn("Rajesh Sharma", raw_snap)
        self.assertNotIn("9999988888", raw_snap)
        cursor_1 = snap["snapshot_cursor"]

        # 2. Update student 1 -> emits UPSERT with new name/class/section
        st, _ = _http_request(
            "PUT",
            f"/api/v1/students/{s1_id}",
            token=t["admin_token"],
            json_body={
                "name": "Aarav Verma",
                "roll_number": "R-01A",
                "class_id": t["class_b_id"],
                "section_id": t["section_b_id"],
                "parent_name": "Rajesh Verma",
                "parent_phone": "7777766666",
            },
        )
        self.assertEqual(st, 200)

        # 3. Deactivate student 1 (with embedding) AND student 2 (without embedding)
        st, _ = _http_request("DELETE", f"/api/v1/students/{s1_id}", token=t["admin_token"])
        self.assertEqual(st, 200)
        st, _ = _http_request("DELETE", f"/api/v1/students/{s2_id}", token=t["admin_token"])
        self.assertEqual(st, 200)

        # Verify embedding DELETE tombstone AND student DELETE tombstones exist
        db = self.SessionLocal()
        try:
            emb_dels = (
                db.query(EmbeddingSyncChange)
                .filter(
                    EmbeddingSyncChange.institute_id == t["institute_id"],
                    EmbeddingSyncChange.student_id == s1_id,
                    EmbeddingSyncChange.change_type == "DELETE",
                )
                .count()
            )
            self.assertEqual(emb_dels, 1)
            stu2_dels = (
                db.query(StudentSyncChange)
                .filter(
                    StudentSyncChange.institute_id == t["institute_id"],
                    StudentSyncChange.student_id == s2_id,
                    StudentSyncChange.change_type == "DELETE",
                )
                .count()
            )
            self.assertEqual(stu2_dels, 1)
        finally:
            db.close()

        # Incremental changes since cursor_1 return DELETE tombstones (because s1 and s2 are now INACTIVE)
        st, chg = _http_request(
            "GET",
            "/api/v1/device/students/changes",
            query_string=f"cursor={cursor_1}",
            token=t["device_token"],
        )
        self.assertEqual(st, 200, chg)
        self.assertFalse(chg["resync_required"])
        self.assertEqual(len(chg["changes"]), 3)
        self.assertTrue(all(c["change_type"] == "DELETE" for c in chg["changes"]))
        self.assertNotIn("parent_name", json.dumps(chg))

        # Snapshot now returns 0 active students
        st, snap_after = _http_request(
            "GET",
            "/api/v1/device/students/snapshot",
            token=t["device_token"],
        )
        self.assertEqual(st, 200)
        self.assertEqual(snap_after["items"], [])

    def test_02_tenant_isolation_auth_pagination_and_watermark(self):
        t_a = self._seed_tenant("isoA")
        t_b = self._seed_tenant("isoB")

        # Create 3 students in Institute A and 1 in Institute B
        for i in range(1, 4):
            st, _ = _http_request(
                "POST",
                "/api/v1/students",
                token=t_a["admin_token"],
                json_body={
                    "name": f"InstA Student {i}",
                    "roll_number": f"A-{i}",
                    "class_id": t_a["class_a_id"],
                    "section_id": t_a["section_a_id"],
                },
            )
            self.assertEqual(st, 201)

        st, _ = _http_request(
            "POST",
            "/api/v1/students",
            token=t_b["admin_token"],
            json_body={
                "name": "InstB Secret Student",
                "roll_number": "B-1",
                "class_id": t_b["class_a_id"],
                "section_id": t_b["section_a_id"],
            },
        )
        self.assertEqual(st, 201)

        # Human JWT rejected on device endpoints
        for path in ("/api/v1/device/students/snapshot", "/api/v1/device/students/changes"):
            st, _ = _http_request("GET", path, token=t_a["admin_token"])
            self.assertEqual(st, 401)

        # Multi-page snapshot (limit=2) returns only Institute A's 3 students with consistent snapshot_cursor
        st, p1 = _http_request(
            "GET",
            "/api/v1/device/students/snapshot",
            query_string="limit=2",
            token=t_a["device_token"],
        )
        self.assertEqual(st, 200)
        self.assertTrue(p1["has_more"])
        self.assertEqual(len(p1["items"]), 2)
        snap_cursor = p1["snapshot_cursor"]

        st, p2 = _http_request(
            "GET",
            "/api/v1/device/students/snapshot",
            query_string=f"limit=2&after_student_id={p1['next_after_student_id']}&snapshot_cursor={snap_cursor}",
            token=t_a["device_token"],
        )
        self.assertEqual(st, 200)
        self.assertFalse(p2["has_more"])
        self.assertEqual(len(p2["items"]), 1)
        self.assertEqual(p2["snapshot_cursor"], snap_cursor)
        all_names = [item["student_name"] for item in (p1["items"] + p2["items"])]
        self.assertNotIn("InstB Secret Student", all_names)

        # Retention watermark triggers resync_required
        db = self.SessionLocal()
        try:
            db.execute(
                text("UPDATE institutes SET student_retention_watermark = :wm WHERE id = :id"),
                {"wm": snap_cursor, "id": t_a["institute_id"]},
            )
            db.commit()
        finally:
            db.close()

        st, resync_resp = _http_request(
            "GET",
            "/api/v1/device/students/changes",
            query_string=f"cursor={max(0, snap_cursor - 1)}",
            token=t_a["device_token"],
        )
        self.assertEqual(st, 200)
        self.assertTrue(resync_resp["resync_required"])
        self.assertEqual(resync_resp["changes"], [])

    def test_03_transaction_rollback_on_failure(self):
        t = self._seed_tenant("rb")
        with patch.object(StudentSyncChange, "__init__", side_effect=RuntimeError("Simulated sync failure")):
            with self.assertRaises(RuntimeError):
                _http_request(
                    "POST",
                    "/api/v1/students",
                    token=t["admin_token"],
                    json_body={
                        "name": "Rollback Student",
                        "roll_number": "RB-01",
                        "class_id": t["class_a_id"],
                        "section_id": t["section_a_id"],
                    },
                )
        db = self.SessionLocal()
        try:
            self.assertEqual(
                db.query(Student).filter(Student.institute_id == t["institute_id"]).count(),
                0,
            )
            self.assertEqual(
                db.query(StudentSyncChange).filter(StudentSyncChange.institute_id == t["institute_id"]).count(),
                0,
            )
        finally:
            db.close()

    def test_04_pg_concurrent_mutations_and_snapshot_changes_consistency(self):
        t = self._seed_tenant("conc")

        def create_one(idx: int):
            st, body = _http_request(
                "POST",
                "/api/v1/students",
                token=t["admin_token"],
                json_body={
                    "name": f"Concurrent Student {idx}",
                    "roll_number": f"C-{idx}",
                    "class_id": t["class_a_id"],
                    "section_id": t["section_a_id"],
                },
            )
            return st, body

        def read_snapshot():
            return _http_request(
                "GET",
                "/api/v1/device/students/snapshot",
                query_string="limit=50",
                token=t["device_token"],
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            create_futs = [pool.submit(create_one, i) for i in range(1, 11)]
            snap_fut = pool.submit(read_snapshot)
            for f in create_futs:
                st, _ = f.result()
                self.assertEqual(st, 201)
            snap_st, snap_body = snap_fut.result()
            self.assertEqual(snap_st, 200)

        # Applying incremental changes after snap_body["snapshot_cursor"] must yield all 10 students
        st, chg = _http_request(
            "GET",
            "/api/v1/device/students/changes",
            query_string=f"cursor={snap_body['snapshot_cursor']}",
            token=t["device_token"],
        )
        self.assertEqual(st, 200)
        final_ids = {item["student_id"] for item in snap_body["items"]}
        for c in chg["changes"]:
            if c["change_type"] == "UPSERT":
                final_ids.add(c["student_id"])
            else:
                final_ids.discard(c["student_id"])
        self.assertEqual(len(final_ids), 10)


if __name__ == "__main__":
    unittest.main()
