import json
import os
import sys
import tempfile
import threading
import unittest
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
from services.camera_service import CameraService
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.device_coordinator import (
    CoordinatorNetworkError,
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase
from services.local_recognition_service import LocalRecognitionService
from services.student_metadata_sync_service import StudentMetadataSyncService
from services.sync_gate import IdentityTransitionInProgressError
from ui.main_window import MainWindow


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


def _pump_events_until(predicate, *, timeout_sec: float = 3.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bool(predicate())


class PeriodicBackgroundSyncTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_initial_cursors(self) -> None:
        self.db.upsert_staging_embedding(
            student_id=101,
            embedding_id=1001,
            model_version="dlib-128d",
            embedding_str=json.dumps(_unit_vec(1)),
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

    def _build_stack(self, transport):
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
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

    def test_01_02_03_timer_triggers_all_three_syncs_off_ui_thread_and_updates_ui(self) -> None:
        self._seed_initial_cursors()
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-timer-1",
        )
        ui_thread_id = threading.get_ident()
        call_threads: list[int] = []
        called_endpoints: list[str] = []

        def handler(method, url, json_body, headers, params):
            call_threads.append(threading.get_ident())
            called_endpoints.append(url)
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
            if "/device/embeddings/changes" in url:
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
            if "/device/students/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 3,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/attendance/batch"):
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "results": [
                            {
                                "client_event_id": "evt-timer-1",
                                "student_id": 101,
                                "outcome": "CREATED",
                                "attendance_id": 9001,
                                "detail": "Recorded",
                            }
                        ],
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        win = MainWindow(
            coordinator=coordinator,
            enrollment_service=enrollment,
            local_db=self.db,
            periodic_sync_interval_ms=100,
            enable_periodic_sync=True,
        )
        try:
            self.assertTrue(win._periodic_sync_timer.isActive())
            ok = _pump_events_until(
                lambda: len(self.db.get_pending_attendance()) == 0
                and win.sync_status_page.last_attendance_upload_value.text() != "Never"
            )
            self.assertTrue(ok)
            self.assertTrue(all(tid != ui_thread_id for tid in call_threads))
            self.assertTrue(any("/device/embeddings/changes" in u for u in called_endpoints))
            self.assertTrue(any("/device/students/changes" in u for u in called_endpoints))
            self.assertTrue(any(u.endswith("/device/attendance/batch") for u in called_endpoints))
            self.assertNotEqual(win.sync_status_page.last_embedding_sync_value.text(), "Never")
            self.assertNotEqual(win.sync_status_page.last_metadata_sync_value.text(), "Never")
            self.assertNotEqual(win.sync_status_page.last_attendance_upload_value.text(), "Never")
            self.assertEqual(win.sync_status_page.pending_attendance_value.text(), "0")
            self.assertEqual(win.sync_status_page.last_error_value.text(), "None")
        finally:
            win.close()

    def test_04_05_duplicate_timer_and_manual_sync_cannot_overlap(self) -> None:
        self._seed_initial_cursors()
        entered = threading.Event()
        allow_finish = threading.Event()

        def handler(method, url, json_body, headers, params):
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
            if url.endswith("/device/me"):
                entered.set()
                self.assertTrue(allow_finish.wait(timeout=5.0))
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
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        win = MainWindow(
            coordinator=coordinator,
            enrollment_service=enrollment,
            local_db=self.db,
            enable_periodic_sync=False,
        )
        try:
            self.assertTrue(win.trigger_periodic_sync())
            self.assertTrue(entered.wait(timeout=5.0))
            # Duplicate timer trigger and manual trigger must both be rejected while running
            self.assertFalse(win.trigger_periodic_sync())
            self.assertFalse(win.sync_status_page.start_sync("sync_incremental"))
            self.assertEqual(len(win._active_workers), 1)
            allow_finish.set()
            self.assertTrue(
                _pump_events_until(lambda: win.sync_status_page._active_worker is None)
            )
        finally:
            win.close()

    def test_06_identity_transition_blocks_periodic_sync(self) -> None:
        self._seed_initial_cursors()

        def handler(method, url, json_body, headers, params):
            return _FakeResponse(500, {"detail": "should not be called"})

        _, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        with self.db.sync_gate.transition_session(timeout=5.0):
            with self.assertRaises(IdentityTransitionInProgressError):
                coordinator.run_periodic_sync()

    def test_07_temporary_network_failure_preserves_local_caches_and_queue(self) -> None:
        from datetime import datetime, timezone

        self._seed_initial_cursors()
        self.db.record_device_authorization(
            authorized_at_utc=datetime.now(timezone.utc).isoformat()
        )
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-net-1",
        )

        def handler(method, url, json_body, headers, params):
            raise requests.ConnectionError("Temporary network outage")

        _, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        with self.assertRaises(CoordinatorNetworkError):
            coordinator.run_periodic_sync()

        self.assertEqual(len(self.db.read_active_embeddings("dlib-128d")), 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))
        self.assertEqual(len(self.db.get_pending_attendance()), 1)
        self.assertEqual(self.db.load_device_config()["device_status"], "ACTIVE")

    def test_08_http_401_follows_token_refresh_behavior(self) -> None:
        self._seed_initial_cursors()
        token_count = 0

        def handler(method, url, json_body, headers, params):
            nonlocal token_count
            if url.endswith("/device/auth/token"):
                token_count += 1
                return _FakeResponse(
                    200,
                    {
                        "access_token": f"jwt-{token_count}",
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
            if "/device/embeddings/changes" in url:
                if headers["Authorization"] == "Bearer jwt-1":
                    return _FakeResponse(401, {"detail": "Expired JWT"})
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        auth, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        res = coordinator.run_periodic_sync()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(token_count, 2)
        self.assertEqual(auth._access_token, "jwt-2")

    def test_09_15_http_403_stops_unauthorized_sync_and_suspension_skips_future_ticks(self) -> None:
        self._seed_initial_cursors()
        http_calls = 0

        def handler(method, url, json_body, headers, params):
            nonlocal http_calls
            http_calls += 1
            if url.endswith("/device/auth/token"):
                return _FakeResponse(403, {"detail": "Device suspended by admin"})
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.run_periodic_sync()
        self.assertEqual(ctx.exception.reason, "DEVICE_SUSPENDED")
        self.assertEqual(http_calls, 1)

        # Future periodic sync ticks must skip without making HTTP calls until reauthorized
        skipped = coordinator.run_periodic_sync()
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["reason"], "DEVICE_SUSPENDED")
        self.assertEqual(http_calls, 1)

    def test_10_13_partial_attendance_failure_preserves_event_and_respects_backoff(self) -> None:
        self._seed_initial_cursors()
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-ok-1",
        )
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.94,
            device_event_time_utc="2026-12-10T10:06:00Z",
            client_event_id="evt-missing-2",
        )
        batch_calls = 0

        def handler(method, url, json_body, headers, params):
            nonlocal batch_calls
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
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/attendance/batch"):
                batch_calls += 1
                # Confirm only evt-ok-1; omit evt-missing-2 to simulate partial failure
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "results": [
                            {
                                "client_event_id": "evt-ok-1",
                                "student_id": 101,
                                "outcome": "CREATED",
                                "attendance_id": 9001,
                                "detail": "Recorded",
                            }
                        ],
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        res = coordinator.run_periodic_sync()
        self.assertEqual(res["attendance"]["synced"], 1)
        self.assertEqual(res["attendance"]["retry_scheduled"], 1)
        self.assertEqual(res["attendance"]["still_pending"], 1)

        # Second immediate cycle must NOT tight-loop retry evt-missing-2 while next_retry_at is in future
        res2 = coordinator.run_periodic_sync()
        self.assertEqual(res2["attendance"]["received"], 0)
        self.assertEqual(batch_calls, 1)

    def test_11_12_shutdown_stops_timer_and_ignores_late_signals(self) -> None:
        self._seed_initial_cursors()

        def handler(method, url, json_body, headers, params):
            return _FakeResponse(500, {"detail": "unused"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        win = MainWindow(
            coordinator=coordinator,
            enrollment_service=enrollment,
            local_db=self.db,
            periodic_sync_interval_ms=5000,
            enable_periodic_sync=True,
        )
        self.assertTrue(win._periodic_sync_timer.isActive())
        win.sync_status_page.feedback_label.setText("Before Shutdown")
        win.close()
        self.assertFalse(win._periodic_sync_timer.isActive())
        self.assertFalse(win.trigger_periodic_sync())
        # Late signal callback must not modify closing window
        win.sync_status_page._on_sync_ok("periodic_sync", {"status": "ok"})
        self.assertEqual(win.sync_status_page.feedback_label.text(), "Before Shutdown")

    def test_14_embedding_and_metadata_cursors_remain_independent(self) -> None:
        self._seed_initial_cursors()

        def handler(method, url, json_body, headers, params):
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
            if "/device/embeddings/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 7,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 4,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        coordinator.run_periodic_sync()
        self.assertEqual(self.db.get_sync_state("dlib-128d")["last_cursor"], 7)
        self.assertEqual(self.db.get_student_sync_state()["last_cursor"], 4)


if __name__ == "__main__":
    unittest.main()
