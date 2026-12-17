import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from PySide6.QtWidgets import QApplication  # noqa: E402
from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.camera_service import CameraService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.device_coordinator import DeviceCoordinator  # noqa: E402
from services.device_enrollment_service import DeviceEnrollmentService  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402
from ui.attendance_page import AttendancePage  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


class MockCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._store[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._store.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        key = self.get_db_key(institute_slug, device_identifier)
        if key is None:
            raw = os.urandom(32)
            self._store[_account_key(institute_slug, device_identifier, "db_key")] = raw.hex()
            return raw
        return key

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        val = self._store.get(_account_key(institute_slug, device_identifier, "db_key"))
        return bytes.fromhex(val) if val is not None else None

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class MockResponse:
    def __init__(self, status_code: int, json_data: Any = None) -> None:
        self.status_code = status_code
        self._json_data = json_data

    def json(self) -> Any:
        return self._json_data


class ScriptedTransport:
    def __init__(self, handler: Callable[[dict[str, Any]], Any]) -> None:
        self._handler = handler

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Any:
        res = self._handler({"method": method, "url": url, "params": params, "json": json, "headers": headers})
        if isinstance(res, Exception):
            raise res
        return res


class FakeVideoCapture:
    def __init__(self, *, opened: bool = True, frame: Optional[np.ndarray] = None) -> None:
        self._opened = opened
        self._frame = frame if frame is not None else np.zeros((16, 16, 3), dtype=np.uint8)
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self):
        if not self._opened:
            return False, None
        return True, self._frame

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class TestPhaseE52d3AttendanceUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "att_ui_test.db"
        self.cred_store = MockCredentialStore()
        key = self.cred_store.get_or_create_db_key("lpu", "cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=key)
        self.local_db.initialize()
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.cred_store.set_device_secret("lpu", "cam-01", "secret-123")
        self.fake_cap = FakeVideoCapture(opened=True)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _vec(self, base: float) -> np.ndarray:
        return np.array([round(base + i * 0.001, 5) for i in range(128)], dtype=np.float64)

    def _build_coordinator(
        self,
        *,
        transport_handler: Optional[Callable[[dict[str, Any]], Any]] = None,
        face_locations_fn: Optional[Callable[[np.ndarray], list]] = None,
        face_encodings_fn: Optional[Callable[[np.ndarray, list], list]] = None,
        cap_factory: Optional[Callable[[int], Any]] = None,
    ) -> DeviceCoordinator:
        v1 = self._vec(0.1)

        def default_handler(call: dict[str, Any]):
            url = call["url"]
            if url.endswith("/device/auth/token"):
                return MockResponse(
                    200,
                    {
                        "access_token": "jwt-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/device/me"):
                return MockResponse(
                    200,
                    {
                        "device_id": 15,
                        "institute_id": 1,
                        "device_identifier": "cam-01",
                        "device_name": "Gate Cam",
                        "status": "ACTIVE",
                        "credential_version": 1,
                    },
                )
            if url.endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 5,
                        "items": [
                            {
                                "student_id": 101,
                                "embedding_id": 1,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(v1.tolist()),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 5,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        transport = ScriptedTransport(transport_handler or default_handler)
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        att_sync = AttendanceSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        rec = LocalRecognitionService(local_db=self.local_db, cooldown_seconds=30.0)
        cam = CameraService(
            capture_factory=cap_factory or (lambda idx: self.fake_cap),
            face_locations_fn=face_locations_fn or (lambda rgb: [(1, 8, 8, 1)]),
            face_encodings_fn=face_encodings_fn or (lambda rgb, locs: [v1]),
        )
        return DeviceCoordinator(
            local_db=self.local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
        )

    def _wait_until(self, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        self.app.processEvents()
        self.assertTrue(predicate(), "Timed out waiting for Qt worker condition")

    def test_01_02_03_page_construction_worker_start_stop_and_duplicate_prevention(self):
        coord = self._build_coordinator()
        coord.startup()
        page = AttendancePage(coordinator=coord, recognition_interval_sec=0.20)
        try:
            self.assertTrue(page.on_page_entered())
            self.assertIsNotNone(page._worker)
            self.assertTrue(page._worker.isRunning())
            # Duplicate worker must be prevented
            self.assertFalse(page.start_recognition())
            self._wait_until(lambda: not page.preview_label.pixmap().isNull())
        finally:
            page.stop_recognition()
            self.assertIsNone(page._worker)
            self.assertGreaterEqual(self.fake_cap.release_calls, 1)
            page.close()

    def test_04_camera_unavailable_shows_camera_error(self):
        bad_cap = FakeVideoCapture(opened=False)
        coord = self._build_coordinator(cap_factory=lambda idx: bad_cap)
        coord.startup()
        page = AttendancePage(coordinator=coord, recognition_interval_sec=0.20)
        try:
            self.assertTrue(page.on_page_entered())
            self._wait_until(lambda: page.current_state == "CAMERA_ERROR")
            self.assertIn("Camera error", page.attendance_result_label.text())
        finally:
            page.stop_recognition()
            page.close()

    def test_05_06_07_no_face_multiple_faces_and_unknown_student(self):
        mode = {"locs": [], "vec": self._vec(5.0)}
        coord = self._build_coordinator(
            face_locations_fn=lambda rgb: mode["locs"],
            face_encodings_fn=lambda rgb, locs: [mode["vec"]],
        )
        coord.startup()
        page = AttendancePage(coordinator=coord, recognition_interval_sec=0.20)
        try:
            self.assertTrue(page.on_page_entered())
            self._wait_until(lambda: page.current_state == "NO_FACE")

            mode["locs"] = [(0, 4, 4, 0), (5, 9, 9, 5)]
            self._wait_until(lambda: page.current_state == "MULTIPLE_FACES")

            mode["locs"] = [(0, 4, 4, 0)]
            self._wait_until(lambda: page.current_state == "UNKNOWN_PERSON")
            self.assertEqual(self.local_db.get_pending_attendance(), [])
        finally:
            page.stop_recognition()
            page.close()

    def test_08_09_successful_recognition_local_queue_and_cooldown(self):
        coord = self._build_coordinator()
        coord.startup()
        page = AttendancePage(coordinator=coord, recognition_interval_sec=0.20)
        try:
            self.assertTrue(page.on_page_entered())
            self._wait_until(lambda: page.current_state in ("ATTENDANCE_QUEUED", "ALREADY_MARKED"))
            self.assertEqual(page.student_label.text(), "Student #101")
            self.assertNotIn("Attendance synced", page.attendance_result_label.text())
            self.assertEqual(len(self.local_db.get_pending_attendance()), 1)
            self.assertEqual(page.pending_count_label.text(), "Pending Sync: 1")

            # Subsequent tick hits cooldown -> ALREADY_MARKED
            self._wait_until(lambda: page.current_state == "ALREADY_MARKED")
            self.assertEqual(len(self.local_db.get_pending_attendance()), 1)
        finally:
            page.stop_recognition()
            page.close()

    def test_10_device_blocked_state_prevents_camera_start(self):
        coord = self._build_coordinator()
        coord.startup()
        coord._invalidate_for_security("DEVICE_SUSPENDED", "Device is suspended")
        page = AttendancePage(coordinator=coord)
        try:
            self.assertFalse(page.on_page_entered())
            self.assertEqual(page.current_state, "DEVICE_BLOCKED")
            self.assertIsNone(page._worker)
        finally:
            page.close()

    def test_11_offline_status_displayed_when_cached(self):
        v1 = self._vec(0.1)
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 101,
                    "model_version": "dlib-128d",
                    "embedding_id": 1,
                    "embedding": json.dumps(v1.tolist()),
                }
            ],
            next_cursor=1,
        )
        self.local_db.update_device_status("ACTIVE", last_sync_at="2026-12-11T10:00:00+00:00")
        from datetime import datetime, timezone
        self.local_db.record_device_authorization(authorized_at_utc=datetime.now(timezone.utc).isoformat())

        coord = self._build_coordinator(
            transport_handler=lambda c: requests.ConnectionError("Offline")
        )
        coord.startup()
        page = AttendancePage(coordinator=coord)
        try:
            self.assertEqual(page.current_state, "OFFLINE")
            self.assertIn("Offline", page.connection_status_label.text())
        finally:
            page.close()

    def test_12_13_leaving_page_releases_camera_and_shutdown_terminates_worker(self):
        coord = self._build_coordinator()
        coord.startup()
        enroll_svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
        )
        win = MainWindow(
            coordinator=coord,
            enrollment_service=enroll_svc,
            local_db=self.local_db,
        )
        win.attendance_page._recognition_interval_sec = 0.20

        win.navigate_to("attendance")
        worker = win.attendance_page._worker
        self.assertIsNotNone(worker)
        self._wait_until(lambda: worker.isRunning())

        # Leaving AttendancePage stops worker & releases camera, but coordinator stays ready
        win.navigate_to("dashboard")
        self.assertIsNone(win.attendance_page._worker)
        self.assertFalse(self.fake_cap.isOpened())
        self.assertGreaterEqual(self.fake_cap.release_calls, 1)
        self.assertTrue(coord.get_status().ready)

        # Re-enter AttendancePage then close MainWindow -> worker terminated & coordinator shut down
        self.fake_cap = FakeVideoCapture(opened=True)
        win.navigate_to("attendance")
        worker2 = win.attendance_page._worker
        self.assertIsNotNone(worker2)
        win.close()
        self.assertFalse(worker2.isRunning())
        self.assertFalse(coord.get_status().ready)


if __name__ == "__main__":
    unittest.main()
