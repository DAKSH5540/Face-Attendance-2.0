import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from services.attendance_sync_service import AttendanceSyncService
from services.camera_service import CameraService
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.device_coordinator import DeviceCoordinator
from services.device_enrollment_service import (
    DeviceEnrollmentService,
    DeviceEnrollmentSyncInProgressError,
)
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import (
    LocalDatabase,
    PendingAttendanceBlockingTransitionError,
)
from services.local_recognition_service import LocalRecognitionService
from services.student_metadata_sync_service import StudentMetadataSyncService


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeTransport:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def request(self, method: str, url: str, *, json=None, headers=None, params=None, timeout: float = 15.0):
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers, "params": params})
        return self._handler(method, url, json, headers=headers)


class _DummyCamera(CameraService):
    def __init__(self):
        super().__init__()
        self._opened = True

    def is_opened(self) -> bool:
        return self._opened

    def release(self) -> None:
        self._opened = False


def _unit_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=128).astype(np.float64)
    vec /= np.linalg.norm(vec)
    return vec.tolist()


class MultiInstituteCacheIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "local.db"
        self.cred_store = MockCredentialStore()
        self.db_key = self.cred_store.get_or_create_db_key("_local_db", "encryption_key")
        self.db = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        self.db.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_institute_a(self, *, with_pending_attendance: bool = False, with_synced_attendance: bool = False) -> None:
        self.db.save_device_config(
            institute_slug="inst-a",
            institute_id=1,
            device_id=10,
            device_identifier="kiosk-a",
            device_name="Kiosk A",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at="2026-12-10T10:00:00Z",
        )
        self.cred_store.set_device_secret("inst-a", "kiosk-a", "secret-a")

        vec_a = _unit_vec(1)
        self.db.upsert_staging_embedding(
            student_id=101,
            embedding_id=1001,
            model_version="dlib-128d",
            embedding_str=json.dumps(vec_a),
        )
        self.db.commit_snapshot_atomically("dlib-128d", 5)

        self.db.upsert_student_metadata_staging(
            student_id=101,
            student_name="Alice A",
            roll_number="A-01",
            class_name="10",
            section_name="A",
            student_status="ACTIVE",
        )
        self.db.commit_student_snapshot_atomically(3)

        if with_pending_attendance:
            self.db.enqueue_attendance(
                student_id=101,
                confidence_score=0.95,
                device_event_time_utc="2026-12-10T10:05:00Z",
                client_event_id="evt-pending-1",
            )
        if with_synced_attendance:
            cid = self.db.enqueue_attendance(
                student_id=101,
                confidence_score=0.96,
                device_event_time_utc="2026-12-10T09:00:00Z",
                client_event_id="evt-synced-1",
            )
            self.db.mark_attendance_synced(cid, "RECORDED")

    def test_same_identity_update_preserves_caches_and_last_sync(self) -> None:
        self._seed_institute_a()
        self.db.save_device_config(
            institute_slug="inst-a",
            institute_id=1,
            device_id=10,
            device_identifier="kiosk-a",
            device_name="Kiosk A Renamed",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=None,
        )
        cfg = self.db.load_device_config()
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["device_name"], "Kiosk A Renamed")
        self.assertEqual(cfg["last_sync_at"], "2026-12-10T10:00:00Z")
        self.assertEqual(len(self.db.read_active_embeddings("dlib-128d")), 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))
        self.assertEqual(self.db.get_sync_state("dlib-128d")["last_cursor"], 5)
        self.assertEqual(self.db.get_student_sync_state()["last_cursor"], 3)

    def _queue_counts(self) -> dict[str, int]:
        conn = self.db._connect()
        try:
            rows = conn.execute(
                "SELECT sync_status, COUNT(*) AS cnt FROM attendance_queue GROUP BY sync_status"
            ).fetchall()
            counts = {"PENDING": 0, "SYNCED": 0, "TERMINAL_REJECTED": 0}
            for r in rows:
                counts[r["sync_status"]] = int(r["cnt"])
            return counts
        finally:
            conn.close()

    def test_institute_change_without_pending_attendance_clears_caches_and_preserves_synced_history(self) -> None:
        self._seed_institute_a(with_pending_attendance=False, with_synced_attendance=True)
        # Also leave something in staging tables to verify they are wiped too
        self.db.upsert_staging_embedding(
            student_id=102,
            embedding_id=1002,
            model_version="dlib-128d",
            embedding_str=json.dumps(_unit_vec(2)),
        )
        self.db.upsert_student_metadata_staging(
            student_id=102,
            student_name="Staged A",
            roll_number="A-02",
            class_name="10",
            section_name="A",
            student_status="ACTIVE",
        )

        self.db.save_device_config(
            institute_slug="inst-b",
            institute_id=2,
            device_id=20,
            device_identifier="kiosk-b",
            device_name="Kiosk B",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=None,
        )

        cfg = self.db.load_device_config()
        self.assertEqual(cfg["institute_id"], 2)
        self.assertEqual(cfg["institute_slug"], "inst-b")
        self.assertEqual(cfg["device_identifier"], "kiosk-b")
        self.assertIsNone(cfg["last_sync_at"])

        self.assertEqual(self.db.read_active_embeddings("dlib-128d"), [])
        self.assertIsNone(self.db.get_sync_state("dlib-128d"))
        self.assertIsNone(self.db.get_student_metadata(101))
        self.assertIsNone(self.db.get_student_sync_state())

        # Staging tables and student_metadata cleared
        conn = self.db._connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM snapshot_staging").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM student_metadata").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM student_metadata_staging").fetchone()[0], 0)
        finally:
            conn.close()

        # Synced attendance history preserved
        stats = self._queue_counts()
        self.assertEqual(stats["SYNCED"], 1)
        self.assertEqual(stats["PENDING"], 0)

    def test_device_identifier_change_without_pending_attendance_clears_caches(self) -> None:
        self._seed_institute_a(with_pending_attendance=False)

        self.db.save_device_config(
            institute_slug="inst-a",
            institute_id=1,
            device_id=11,
            device_identifier="kiosk-a-2",
            device_name="Kiosk A2",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=None,
        )

        cfg = self.db.load_device_config()
        self.assertEqual(cfg["device_identifier"], "kiosk-a-2")
        self.assertIsNone(cfg["last_sync_at"])
        self.assertEqual(self.db.read_active_embeddings("dlib-128d"), [])
        self.assertIsNone(self.db.get_sync_state("dlib-128d"))
        self.assertIsNone(self.db.get_student_sync_state())

    def test_institute_change_blocked_when_pending_attendance_exists(self) -> None:
        self._seed_institute_a(with_pending_attendance=True)

        with self.assertRaises(PendingAttendanceBlockingTransitionError):
            self.db.save_device_config(
                institute_slug="inst-b",
                institute_id=2,
                device_id=20,
                device_identifier="kiosk-b",
                device_name="Kiosk B",
                timezone_name="Asia/Kolkata",
                model_version="dlib-128d",
                device_status="ACTIVE",
                last_sync_at=None,
            )

        # Config, caches, and pending attendance must remain untouched
        cfg = self.db.load_device_config()
        self.assertEqual(cfg["institute_id"], 1)
        self.assertEqual(cfg["device_identifier"], "kiosk-a")
        self.assertEqual(len(self.db.read_active_embeddings("dlib-128d")), 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))
        self.assertEqual(self._queue_counts()["PENDING"], 1)

    def test_device_identifier_change_blocked_when_pending_attendance_exists(self) -> None:
        self._seed_institute_a(with_pending_attendance=True)

        with self.assertRaises(PendingAttendanceBlockingTransitionError):
            self.db.save_device_config(
                institute_slug="inst-a",
                institute_id=1,
                device_id=11,
                device_identifier="kiosk-a-new",
                device_name="Kiosk A New",
                timezone_name="Asia/Kolkata",
                model_version="dlib-128d",
                device_status="ACTIVE",
                last_sync_at=None,
            )

        cfg = self.db.load_device_config()
        self.assertEqual(cfg["device_identifier"], "kiosk-a")
        self.assertEqual(self._queue_counts()["PENDING"], 1)

    def test_device_auth_invalidates_cached_jwt_on_identity_change(self) -> None:
        self._seed_institute_a()

        def handler(method, url, json_body=None, headers=None):
            if json_body["institute_slug"] == "inst-a":
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-a",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            return _FakeResponse(
                200,
                {
                    "access_token": "jwt-inst-b",
                    "token_type": "bearer",
                    "expires_in": 900,
                    "device_id": 20,
                    "institute_id": 2,
                },
            )

        transport = _FakeTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )

        token_a = auth.get_valid_token()
        self.assertEqual(token_a, "jwt-inst-a")

        # Switch to Institute B
        self.db.save_device_config(
            institute_slug="inst-b",
            institute_id=2,
            device_id=20,
            device_identifier="kiosk-b",
            device_name="Kiosk B",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=None,
        )
        self.cred_store.set_device_secret("inst-b", "kiosk-b", "secret-b")

        token_b = auth.get_valid_token()
        self.assertEqual(token_b, "jwt-inst-b")
        self.assertEqual(len(transport.calls), 2)

    def test_enrollment_service_blocks_during_active_sync_and_clears_caches_on_switch(self) -> None:
        self._seed_institute_a(with_pending_attendance=False)
        rec = LocalRecognitionService(local_db=self.db)
        rec.reload_embeddings()
        self.assertEqual(rec.cached_count, 1)

        def handler(method, url, json=None, headers=None):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-a",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/devices/enroll"):
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "PENDING",
                    },
                )
            return _FakeResponse(404, {"detail": "not found"})

        transport = _FakeTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        # Prime cached JWT for Institute A
        self.assertEqual(auth.get_valid_token(), "jwt-inst-a")

        emb_sync = EmbeddingSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        att_sync = AttendanceSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        cam = _DummyCamera()
        coordinator = DeviceCoordinator(
            local_db=self.db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
        )
        coordinator._ready = True
        coordinator._server_authorized = True

        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            recognition_service=rec,
            coordinator=coordinator,
        )

        # Active sync lock must block re-enrollment
        with emb_sync._sync_lock:
            with self.assertRaises(DeviceEnrollmentSyncInProgressError):
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )

        # Now enroll cleanly into Institute B
        result = enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        self.assertEqual(result["institute_id"], 2)
        self.assertEqual(rec.cached_count, 0)
        self.assertIsNone(auth._access_token)
        self.assertFalse(cam.is_opened())
        status = coordinator.get_status()
        self.assertFalse(status.ready)
        self.assertFalse(status.server_authorized)
        self.assertFalse(status.offline_mode)
        # Old device secret in credential store is scoped to inst-a:kiosk-a, not inst-b:kiosk-b
        self.assertEqual(self.cred_store.get_device_secret("inst-a", "kiosk-a"), "secret-a")
        self.assertIsNone(self.cred_store.get_device_secret("inst-b", "kiosk-b"))

    def test_end_to_end_blocked_then_synced_then_reenrolled_to_institute_b(self) -> None:
        self._seed_institute_a(with_pending_attendance=True)
        vec_b = _unit_vec(99)

        def handler(method, url, json_body=None, headers=None):
            if url.endswith("/device/auth/token"):
                if json_body["institute_slug"] == "inst-a":
                    return _FakeResponse(
                        200,
                        {
                            "access_token": "jwt-inst-a",
                            "token_type": "bearer",
                            "expires_in": 900,
                            "device_id": 10,
                            "institute_id": 1,
                        },
                    )
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-b",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 20,
                        "institute_id": 2,
                    },
                )
            if url.endswith("/device/attendance/batch"):
                # Must only be called with Institute A's JWT for Institute A's event
                assert headers["Authorization"] == "Bearer jwt-inst-a"
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "results": [
                            {
                                "client_event_id": "evt-pending-1",
                                "student_id": 101,
                                "outcome": "CREATED",
                                "attendance_id": 9001,
                                "detail": "Recorded",
                            }
                        ],
                    },
                )
            if url.endswith("/devices/enroll"):
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "ACTIVE",
                    },
                )
            if "/device/embeddings/snapshot" in url:
                assert headers["Authorization"] == "Bearer jwt-inst-b"
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 10,
                        "items": [
                            {
                                "student_id": 202,
                                "embedding_id": 2002,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(vec_b),
                            }
                        ],
                        "next_cursor": None,
                        "has_more": False,
                    },
                )
            if "/device/embeddings/changes" in url:
                assert headers["Authorization"] == "Bearer jwt-inst-b"
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 10,
                        "has_more": False,
                    },
                )
            if "/device/students/snapshot" in url:
                assert headers["Authorization"] == "Bearer jwt-inst-b"
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "snapshot_cursor": 10,
                        "items": [
                            {
                                "student_id": 202,
                                "student_name": "Bob B",
                                "roll_number": "B-01",
                                "class_name": "10",
                                "section_name": "A",
                                "student_status": "ACTIVE",
                            }
                        ],
                        "next_cursor": None,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                assert headers["Authorization"] == "Bearer jwt-inst-b"
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 10,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _FakeTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        rec = LocalRecognitionService(local_db=self.db)
        rec.reload_embeddings()
        emb_sync = EmbeddingSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        att_sync = AttendanceSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            recognition_service=rec,
        )

        # 1. Re-enrollment to Institute B must fail while pending attendance exists
        with self.assertRaises(PendingAttendanceBlockingTransitionError):
            enrollment.enroll(
                institute_slug="inst-b",
                enrollment_code="CODE-B",
                device_identifier="kiosk-b",
                device_name="Kiosk B",
            )
        self.assertEqual(self.db.load_device_config()["institute_id"], 1)

        # 2. Sync pending attendance to Institute A
        upload_res = att_sync.sync_pending_attendance()
        self.assertEqual(upload_res["synced"], 1)
        self.assertEqual(self._queue_counts()["PENDING"], 0)

        # 3. Re-enroll to Institute B now succeeds
        enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        enrollment.store_provisioned_secret(
            institute_slug="inst-b",
            device_identifier="kiosk-b",
            device_secret="secret-b",
        )

        # 4. Sync Institute B embeddings & metadata
        emb_sync.sync(model_version="dlib-128d")
        meta_sync.sync()
        rec.reload_embeddings()

        # Institute A student (101) is gone; Institute B student (202) is recognized
        self.assertIsNone(self.db.get_student_metadata(101))
        self.assertIsNotNone(self.db.get_student_metadata(202))
        match_a = rec.recognize_embedding(np.array(_unit_vec(1), dtype=np.float64))
        self.assertFalse(match_a.recognized)
        match_b = rec.recognize_embedding(np.array(vec_b, dtype=np.float64))
        self.assertTrue(match_b.recognized)
        self.assertEqual(match_b.student_id, 202)
        self.assertEqual(self._queue_counts()["SYNCED"], 1)


if __name__ == "__main__":
    unittest.main()
