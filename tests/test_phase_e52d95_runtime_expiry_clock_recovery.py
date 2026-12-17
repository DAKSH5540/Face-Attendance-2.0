import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import requests
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from services.attendance_sync_service import AttendanceSyncService
from services.camera_service import FaceCaptureResult
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService, DeviceUnexpectedResponseError
from services.device_coordinator import (
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase
from services.local_recognition_service import LocalRecognitionService
from services.student_metadata_sync_service import StudentMetadataSyncService
from ui.workers import CameraRecognitionWorker


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _CallbackTransport:
    def __init__(self, fn):
        self._fn = fn

    def request(self, method: str, url: str, *, json=None, headers=None, params=None, timeout: float = 15.0):
        return self._fn(method, url, json, headers, params)


class _FakeClock:
    def __init__(self, initial: datetime) -> None:
        self.now = initial.astimezone(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class _FakeCamera:
    def __init__(self, vec: np.ndarray, *, on_capture=None) -> None:
        self._vec = vec
        self._opened = False
        self._on_capture = on_capture
        self.last_bgr_frame = np.zeros((10, 10, 3), dtype=np.uint8)

    def is_opened(self) -> bool:
        return self._opened

    def open(self) -> None:
        self._opened = True

    def release(self) -> None:
        self._opened = False

    def read_preview_frame(self) -> np.ndarray:
        return self.last_bgr_frame

    def read_single_face_encoding(self) -> FaceCaptureResult:
        if self._on_capture is not None:
            self._on_capture()
        return FaceCaptureResult(status="OK", embedding=self._vec, face_count=1, message="Face captured")


def _unit_vec(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=128).astype(np.float64)
    vec /= np.linalg.norm(vec)
    return vec


class RuntimeExpiryAndClockRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "local.db"
        self.cred_store = MockCredentialStore()
        self.db_key = self.cred_store.get_or_create_db_key("_local_db", "encryption_key")
        self.db = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        self.db.initialize()

        self.t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        self.clock = _FakeClock(self.t0)
        self.vec = _unit_vec(1)

        self.db.save_device_config(
            institute_slug="inst-a",
            institute_id=1,
            device_id=10,
            device_identifier="kiosk-a",
            device_name="Kiosk A",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=self.t0.isoformat(),
        )
        self.cred_store.set_device_secret("inst-a", "kiosk-a", "secret-a")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_fresh_all(self, at: datetime) -> None:
        self.db.record_device_authorization(authorized_at_utc=at.isoformat())
        self.db.upsert_staging_embedding(
            student_id=101,
            embedding_id=1001,
            model_version="dlib-128d",
            embedding_str=json.dumps(self.vec.tolist()),
        )
        self.db.commit_snapshot_atomically("dlib-128d", 1)
        self.db.upsert_student_metadata_staging(
            student_id=101,
            student_name="Alice A",
            roll_number="A-01",
            class_name="10",
            section_name="A",
            student_status="ACTIVE",
        )
        self.db.commit_student_snapshot_atomically(1)
        with self.db._transaction() as conn:
            conn.execute("UPDATE sync_state SET updated_at = ?", (at.isoformat(),))
            conn.execute("UPDATE student_sync_state SET updated_at = ?", (at.isoformat(),))

    def _build_stack(self, transport, *, camera=None):
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            utc_clock=self.clock,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        att_sync = AttendanceSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
            clock_utc=self.clock,
        )
        rec = LocalRecognitionService(local_db=self.db, utc_clock=self.clock)
        cam = camera or _FakeCamera(self.vec)
        coordinator = DeviceCoordinator(
            local_db=self.db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
            utc_clock=self.clock,
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            recognition_service=rec,
            coordinator=coordinator,
        )
        return auth, emb_sync, meta_sync, att_sync, rec, cam, coordinator, enrollment

    @staticmethod
    def _offline_handler(*_args):
        raise requests.ConnectionError("Offline")

    def test_01_03_06_runtime_auth_expiry_blocks_recognition_worker_and_preserves_queue(self) -> None:
        self._seed_fresh_all(self.t0)
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc=self.t0.isoformat(),
            client_event_id="evt-existing-1",
        )
        _, _, _, _, rec, cam, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        coordinator.startup()
        self.assertTrue(coordinator.get_status().ready)

        # Advance clock past 24h while app remains open
        self.clock.now = self.t0 + timedelta(hours=24, seconds=5)
        blocked_events: list[tuple[str, str]] = []
        worker = CameraRecognitionWorker(coordinator, recognition_interval_sec=0.2)
        worker.security_blocked.connect(lambda r, d: blocked_events.append((r, d)))
        worker.start()
        self.assertTrue(worker.wait(3000))
        QCoreApplication.processEvents()

        self.assertEqual(len(blocked_events), 1)
        self.assertEqual(blocked_events[0][0], "OFFLINE_AUTH_EXPIRED")
        self.assertFalse(coordinator.get_status().ready)
        self.assertEqual(rec.cached_count, 0)
        self.assertFalse(cam.is_opened())
        # Pending attendance queue preserved; no new event added
        self.assertEqual(len(self.db.get_pending_attendance()), 1)

    def test_02_runtime_embedding_expiry_invalidates_coordinator_and_periodic_sync(self) -> None:
        self._seed_fresh_all(self.t0)
        # Keep auth fresh at t0 + 12h, while embedding stays at t0
        self.db.record_device_authorization(
            authorized_at_utc=(self.t0 + timedelta(hours=12)).isoformat()
        )
        self.clock.now = self.t0 + timedelta(hours=23)
        _, _, _, _, rec, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        coordinator.startup()
        self.assertTrue(coordinator.get_status().ready)

        # Advance past embedding 24h TTL while auth is still < 24h
        self.clock.now = self.t0 + timedelta(hours=24, seconds=1)
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.run_periodic_sync()
        self.assertEqual(ctx.exception.reason, "EMBEDDING_CACHE_EXPIRED")
        self.assertFalse(coordinator.get_status().ready)
        self.assertEqual(rec.cached_count, 0)

    def test_04_inflight_recognition_cannot_enqueue_after_expiry_mid_capture(self) -> None:
        self._seed_fresh_all(self.t0)

        def expire_during_capture():
            self.clock.now = self.t0 + timedelta(hours=24, seconds=10)

        cam = _FakeCamera(self.vec, on_capture=expire_during_capture)
        _, _, _, _, rec, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler), camera=cam
        )
        coordinator.startup()
        self.assertEqual(len(self.db.get_pending_attendance()), 0)

        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.capture_and_recognize()
        self.assertEqual(ctx.exception.reason, "OFFLINE_AUTH_EXPIRED")
        self.assertEqual(len(self.db.get_pending_attendance()), 0)
        self.assertFalse(coordinator.get_status().ready)
        self.assertEqual(rec.cached_count, 0)

    def test_05_metadata_expires_mid_session_degrades_display_without_blocking(self) -> None:
        self._seed_fresh_all(self.t0)
        # Keep auth & embeddings newer (t0 + 10h) than metadata (t0)
        newer = self.t0 + timedelta(hours=10)
        self.db.record_device_authorization(authorized_at_utc=newer.isoformat())
        with self.db._transaction() as conn:
            conn.execute("UPDATE sync_state SET updated_at = ?", (newer.isoformat(),))

        self.clock.now = self.t0 + timedelta(hours=23)
        _, _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        coordinator.startup()
        res1 = coordinator.capture_and_recognize()
        self.assertTrue(res1.recognized)
        self.assertTrue(res1.metadata_available)
        self.assertEqual(res1.student_name, "Alice A")

        # Advance past metadata 24h TTL while auth & embeddings are still fresh
        self.clock.now = self.t0 + timedelta(hours=24, seconds=5)
        res2 = coordinator.capture_and_recognize()
        self.assertTrue(res2.recognized)
        self.assertFalse(res2.metadata_available)
        self.assertEqual(res2.student_name, "Student #101")
        self.assertTrue(coordinator.get_status().ready)
        self.assertTrue(coordinator.get_status().metadata_degraded)

    def test_07_08_09_10_11_clock_recovery_via_server_verify_and_safeguards(self) -> None:
        # Simulate future-skewed high-watermark (t0 + 5h)
        skewed_future = self.t0 + timedelta(hours=5)
        self._seed_fresh_all(self.t0)
        self.db.observe_utc_timestamp(now_utc=skewed_future.isoformat())

        # Local clock corrected back to t0 + 1h -> offline startup blocked
        self.clock.now = self.t0 + timedelta(hours=1)
        _, _, _, _, _, _, coordinator_off, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator_off.startup()
        self.assertEqual(ctx.exception.reason, "CLOCK_SKEW_DETECTED")
        # Failed attempt did not lower high-watermark
        self.assertEqual(self.db.load_device_config()["last_seen_utc"], skewed_future.isoformat())

        # Wrong identity / 401 / 403 must never lower high-watermark
        def bad_identity_handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/device/me"):
                return _FakeResponse(
                    200,
                    {
                        "device_id": 999,
                        "institute_id": 2,
                        "device_identifier": "other",
                        "status": "ACTIVE",
                        "credential_version": 1,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        auth_bad, _, _, _, _, _, _, _ = self._build_stack(_CallbackTransport(bad_identity_handler))
        with self.assertRaises(DeviceUnexpectedResponseError):
            auth_bad.verify_device_session()
        self.assertEqual(self.db.load_device_config()["last_seen_utc"], skewed_future.isoformat())

        # Valid server /device/me verification resets high-watermark to corrected UTC
        def good_handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-good",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/device/me"):
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "device_identifier": "kiosk-a",
                        "status": "ACTIVE",
                        "credential_version": 1,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        auth_good, _, _, _, _, _, _, _ = self._build_stack(_CallbackTransport(good_handler))
        auth_good.verify_device_session()
        self.assertEqual(self.db.load_device_config()["last_seen_utc"], self.clock.now.isoformat())
        self.assertEqual(self.db.load_device_config()["last_authorized_at"], self.clock.now.isoformat())

        # Offline startup now succeeds with fresh embeddings
        status = coordinator_off.startup()
        self.assertTrue(status.ready)

        # 10. Expired embeddings remain blocked even after clock recovery
        with self.db._transaction() as conn:
            conn.execute(
                "UPDATE sync_state SET updated_at = ?",
                ((self.clock.now - timedelta(hours=25)).isoformat(),),
            )
        with self.assertRaises(CoordinatorSecurityError) as ctx2:
            coordinator_off.startup()
        self.assertEqual(ctx2.exception.reason, "EMBEDDING_CACHE_EXPIRED")

        # 11. Expired authorization remains blocked until fresh server auth
        with self.db._transaction() as conn:
            conn.execute("UPDATE sync_state SET updated_at = ?", (self.clock.now.isoformat(),))
            conn.execute(
                "UPDATE device_config SET last_authorized_at = ?",
                ((self.clock.now - timedelta(hours=25)).isoformat(),),
            )
        with self.assertRaises(CoordinatorSecurityError) as ctx3:
            coordinator_off.startup()
        self.assertEqual(ctx3.exception.reason, "OFFLINE_AUTH_EXPIRED")

    def test_12_identity_transition_safe_during_runtime_expiry_checks(self) -> None:
        self._seed_fresh_all(self.t0)

        def enroll_handler(method, url, json_body, headers, params):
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
            raise requests.ConnectionError("Offline")

        _, _, _, _, rec, _, coordinator, enrollment = self._build_stack(
            _CallbackTransport(enroll_handler)
        )
        coordinator.startup()
        self.clock.now = self.t0 + timedelta(hours=25)
        with self.assertRaises(CoordinatorSecurityError):
            coordinator.capture_and_recognize()

        res = enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        self.assertEqual(res["institute_id"], 2)
        self.assertFalse(coordinator.get_status().ready)
        self.assertEqual(rec.cached_count, 0)
        self.assertFalse(self.db.sync_gate.is_transition_active)


if __name__ == "__main__":
    unittest.main()
