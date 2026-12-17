import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import requests
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from services.attendance_sync_service import AttendanceSyncService
from services.camera_service import CameraService
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.device_coordinator import (
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase
from services.local_recognition_service import LocalRecognitionService
from services.student_metadata_sync_service import StudentMetadataSyncService
from ui.attendance_page import AttendancePage
from ui.sync_status_page import DeviceSyncStatusPage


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


class _DummyCamera(CameraService):
    def __init__(self) -> None:
        super().__init__()
        self._opened = False

    def is_opened(self) -> bool:
        return self._opened

    def release(self) -> None:
        self._opened = False


def _unit_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=128).astype(np.float64)
    vec /= np.linalg.norm(vec)
    return vec.tolist()


class _FakeClock:
    def __init__(self, initial: datetime) -> None:
        self.now = initial.astimezone(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class OfflineCachePolicyTests(unittest.TestCase):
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

    def _seed_auth(self, at: datetime) -> None:
        self.db.record_device_authorization(authorized_at_utc=at.isoformat())

    def _seed_embedding_cache(self, updated_at: datetime, *, snapshot_in_progress: bool = False) -> None:
        self.db.upsert_staging_embedding(
            student_id=101,
            embedding_id=1001,
            model_version="dlib-128d",
            embedding_str=json.dumps(_unit_vec(1)),
        )
        self.db.commit_snapshot_atomically("dlib-128d", 1)
        with self.db._transaction() as conn:
            conn.execute(
                "UPDATE sync_state SET updated_at = ?, snapshot_in_progress = ? WHERE model_version = ?",
                (updated_at.isoformat(), 1 if snapshot_in_progress else 0, "dlib-128d"),
            )

    def _seed_metadata_cache(self, updated_at: datetime, *, snapshot_in_progress: bool = False) -> None:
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
            conn.execute(
                "UPDATE student_sync_state SET updated_at = ?, snapshot_in_progress = ? WHERE id = 1",
                (updated_at.isoformat(), 1 if snapshot_in_progress else 0),
            )

    def _build_stack(self, transport):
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
        rec = LocalRecognitionService(local_db=self.db)
        cam = _DummyCamera()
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
        return auth, emb_sync, meta_sync, att_sync, rec, coordinator, enrollment

    @staticmethod
    def _offline_handler(*_args):
        raise requests.ConnectionError("Offline")

    def test_01_fresh_offline_authorization_and_caches_allow_startup(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)
        self.clock.now = self.t0 + timedelta(hours=23)

        _, _, _, _, rec, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.offline_mode)
        self.assertFalse(status.server_authorized)
        self.assertTrue(status.auth_fresh)
        self.assertTrue(status.embedding_fresh)
        self.assertTrue(status.metadata_fresh)
        self.assertFalse(status.metadata_degraded)
        self.assertEqual(rec.cached_count, 1)
        meta = coordinator.lookup_student_metadata(101)
        self.assertTrue(meta["metadata_available"])
        self.assertEqual(meta["student_name"], "Alice A")

    def test_02_expired_offline_authorization_blocks_startup_and_recognition(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0 + timedelta(hours=20))
        self._seed_metadata_cache(self.t0 + timedelta(hours=20))
        self.clock.now = self.t0 + timedelta(hours=24, seconds=1)

        _, _, _, _, rec, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "OFFLINE_AUTH_EXPIRED")
        status = coordinator.get_status()
        self.assertFalse(status.ready)
        self.assertFalse(status.auth_fresh)
        self.assertEqual(rec.cached_count, 0)

    def test_03_missing_authorization_timestamp_blocks_offline_startup(self) -> None:
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)

        _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "OFFLINE_AUTH_MISSING")
        self.assertFalse(coordinator.get_status().ready)

    def test_04_05_auth_timestamp_refreshed_only_on_server_verify_not_jwt_or_network_fail(self) -> None:
        def online_handler(method, url, json_body, headers, params):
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
                        "device_id": 10,
                        "institute_id": 1,
                        "device_identifier": "kiosk-a",
                        "status": "ACTIVE",
                        "credential_version": 1,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        auth, _, _, _, _, _, _ = self._build_stack(_CallbackTransport(online_handler))
        # Cached JWT alone does not set last_authorized_at
        auth.get_valid_token()
        self.assertIsNone(self.db.load_device_config()["last_authorized_at"])

        # /device/me sets last_authorized_at
        auth.verify_device_session()
        first_auth_ts = self.db.load_device_config()["last_authorized_at"]
        self.assertEqual(first_auth_ts, self.t0.isoformat())

        # Network failure later does not advance last_authorized_at
        self.clock.now = self.t0 + timedelta(hours=2)
        auth_offline, _, _, _, _, _, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(Exception):
            auth_offline.verify_device_session()
        self.assertEqual(self.db.load_device_config()["last_authorized_at"], first_auth_ts)

    def test_06_07_08_09_embedding_freshness_expiry_missing_and_incomplete_snapshot(self) -> None:
        self.clock.now = self.t0 + timedelta(hours=24)
        self._seed_auth(self.clock.now)
        self._seed_metadata_cache(self.clock.now)

        # Missing embedding state
        _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "EMBEDDING_CACHE_MISSING")

        # Incomplete snapshot
        self._seed_embedding_cache(self.clock.now, snapshot_in_progress=True)
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "EMBEDDING_SNAPSHOT_INCOMPLETE")

        # Expired embedding cache
        self._seed_embedding_cache(self.clock.now - timedelta(hours=24, seconds=1))
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "EMBEDDING_CACHE_EXPIRED")

        # Fresh embedding cache
        self._seed_embedding_cache(self.clock.now - timedelta(hours=1))
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.embedding_fresh)

    def test_10_11_12_13_14_15_metadata_freshness_independent_and_degrades_gracefully(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)

        # 12. Missing metadata timestamp -> degraded mode, recognition still allowed
        _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.metadata_degraded)
        self.assertFalse(status.metadata_fresh)
        self.assertFalse(status.metadata_cache_available)
        self.assertTrue(status.embedding_fresh)

        # 13. Incomplete metadata snapshot -> degraded mode
        self._seed_metadata_cache(self.t0, snapshot_in_progress=True)
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.metadata_degraded)
        self.assertFalse(status.metadata_fresh)

        # 11. Expired metadata cache -> degraded mode, displays Student #ID, preserves encrypted metadata
        self._seed_metadata_cache(self.t0 - timedelta(hours=25))
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.metadata_degraded)
        self.assertFalse(status.metadata_fresh)
        meta = coordinator.lookup_student_metadata(101)
        self.assertFalse(meta["metadata_available"])
        self.assertEqual(meta["student_name"], "Student #101")
        # Encrypted metadata is preserved (not deleted)
        self.assertIsNotNone(self.db.get_student_metadata(101))

        # 10. Fresh metadata cache -> full display restored
        self._seed_metadata_cache(self.t0)
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertFalse(status.metadata_degraded)
        self.assertTrue(status.metadata_fresh)
        meta = coordinator.lookup_student_metadata(101)
        self.assertTrue(meta["metadata_available"])
        self.assertEqual(meta["student_name"], "Alice A")

    def test_16_17_18_clock_rollback_tolerance_detection_and_forward_expiry(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)
        # Advance high-watermark to t0 + 1h
        self.db.observe_utc_timestamp(now_utc=(self.t0 + timedelta(hours=1)).isoformat())

        _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )

        # 16. Backward adjustment within 60s tolerance is allowed
        self.clock.now = self.t0 + timedelta(hours=1) - timedelta(seconds=30)
        status = coordinator.startup()
        self.assertTrue(status.ready)

        # 17. Backward adjustment > 60s triggers CLOCK_SKEW_DETECTED
        self.clock.now = self.t0 + timedelta(hours=1) - timedelta(seconds=61)
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "CLOCK_SKEW_DETECTED")
        self.assertFalse(coordinator.get_status().ready)

        # 18. Forward jump > 24h triggers expiry
        self.clock.now = self.t0 + timedelta(hours=25)
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "OFFLINE_AUTH_EXPIRED")

    def test_19_20_network_restoration_recovers_after_expiry_and_preserves_queue(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc=self.t0.isoformat(),
            client_event_id="evt-preserve-1",
        )

        # Expire offline authorization
        self.clock.now = self.t0 + timedelta(hours=30)
        _, _, _, _, _, coordinator_off, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError):
            coordinator_off.startup()
        # Pending attendance preserved!
        self.assertEqual(len(self.db.get_pending_attendance()), 1)

        # Network restored -> online startup succeeds & refreshes auth and caches
        def online_handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-recovered",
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
            if "/device/embeddings/changes" in url or "/device/students/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 2,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator_on, _ = self._build_stack(_CallbackTransport(online_handler))
        status = coordinator_on.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.server_authorized)
        self.assertTrue(status.auth_fresh)
        self.assertEqual(len(self.db.get_pending_attendance()), 1)

    def test_21_22_confirmed_suspension_and_revocation_block_offline_startup(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)

        self.db.update_device_status("SUSPENDED")
        _, _, _, _, _, coordinator, _ = self._build_stack(
            _CallbackTransport(self._offline_handler)
        )
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "DEVICE_SUSPENDED")

        self.db.update_device_status("REVOKED")
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "DEVICE_REVOKED")

    def test_23_24_25_identity_change_resets_auth_freshness_and_ui_displays_policy_status(self) -> None:
        self._seed_auth(self.t0)
        self._seed_embedding_cache(self.t0)
        self._seed_metadata_cache(self.t0)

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
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(enroll_handler))
        # UI pages reflect fresh state before transition
        sync_page = DeviceSyncStatusPage(coordinator=coordinator, local_db=self.db)
        att_page = AttendancePage(coordinator=coordinator)
        sync_page.refresh_from_local()
        self.assertIn("Auth: Fresh", sync_page.cache_freshness_value.text())
        self.assertNotEqual(sync_page.offline_auth_expires_value.text(), "Not Authorized")

        # Re-enroll to Institute B -> resets last_authorized_at
        enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        self.assertIsNone(self.db.load_device_config()["last_authorized_at"])
        self.assertFalse(self.db.sync_gate.is_transition_active)

        sync_page.refresh_from_local()
        att_page.refresh_status()
        self.assertEqual(sync_page.offline_auth_expires_value.text(), "Not Authorized")
        self.assertIn("Auth: Expired/Missing", sync_page.cache_freshness_value.text())


if __name__ == "__main__":
    unittest.main()
