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

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.camera_service import CameraService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.device_coordinator import (  # noqa: E402
    CoordinatorRecognitionResult,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402
from services.student_metadata_sync_service import StudentMetadataSyncService  # noqa: E402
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
    def __init__(self) -> None:
        self._opened = True
        self._frame = np.zeros((16, 16, 3), dtype=np.uint8)
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self):
        return (True, self._frame) if self._opened else (False, None)

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class BlockingWorker(QThread):
    def __init__(self, release_event: threading.Event) -> None:
        super().__init__()
        self._release_event = release_event

    def run(self) -> None:
        self._release_event.wait(timeout=3.0)


class TestPhaseE52d6WorkerLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "lifecycle_test.db"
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
        self.fake_cap = FakeVideoCapture()

    def tearDown(self):
        self.app.processEvents()
        self.tmpdir.cleanup()

    def _vec(self, base: float) -> np.ndarray:
        return np.array([round(base + i * 0.001, 5) for i in range(128)], dtype=np.float64)

    def _build_window(
        self,
        *,
        custom_handler: Optional[Callable[[dict[str, Any]], Any]] = None,
        shutdown_wait_ms: int = 3000,
    ):
        v1 = self._vec(0.1)

        def default_handler(call: dict[str, Any]):
            if custom_handler is not None:
                res = custom_handler(call)
                if res is not None:
                    return res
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
                        "snapshot_cursor": 1,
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
            if url.endswith("/device/students/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "snapshot_cursor": 1,
                        "items": [],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 1,
                    "next_after_student_id": None,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        transport = ScriptedTransport(default_handler)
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
        meta_sync = StudentMetadataSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        rec = LocalRecognitionService(local_db=self.local_db)
        cam = CameraService(
            capture_factory=lambda idx: self.fake_cap,
            face_locations_fn=lambda rgb: [(1, 8, 8, 1)],
            face_encodings_fn=lambda rgb, locs: [v1],
        )
        coord = DeviceCoordinator(
            local_db=self.local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
        )
        enroll_svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        win = MainWindow(
            coordinator=coord,
            enrollment_service=enroll_svc,
            local_db=self.local_db,
            shutdown_wait_ms=shutdown_wait_ms,
        )
        win.attendance_page._recognition_interval_sec = 0.20
        return win, coord

    def _wait_until(self, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        self.app.processEvents()
        self.assertTrue(predicate(), "Timed out waiting for condition")

    def test_01_05_07_normal_shutdown_active_camera_and_repeated_close(self):
        win, coord = self._build_window()
        coord.startup()
        win.navigate_to("attendance")
        worker = win.attendance_page._worker
        self.assertIsNotNone(worker)
        self._wait_until(lambda: worker.isRunning())

        win.close()
        self.assertTrue(win._shutting_down)
        self.assertTrue(win._shutdown_completed)
        self.assertFalse(worker.isRunning())
        self.assertFalse(coord.get_status().ready)
        self.assertGreaterEqual(self.fake_cap.release_calls, 1)

        # Repeated close is idempotent
        win.close()
        self.assertTrue(win._shutdown_completed)

    def test_02_09_worker_exceeding_timeout_defers_close_and_keeps_reference(self):
        win, coord = self._build_window(shutdown_wait_ms=80)
        rel = threading.Event()
        slow = BlockingWorker(rel)
        win.register_worker(slow)
        slow.start()
        self._wait_until(lambda: slow.isRunning())

        # First close times out -> close deferred, worker NOT destroyed or removed
        closed = win.close()
        self.assertFalse(closed)
        self.assertTrue(win._shutting_down)
        self.assertFalse(win._shutdown_completed)
        self.assertIn(slow, win._active_workers)
        self.assertTrue(slow.isRunning())

        # Release worker -> poll timer completes shutdown safely
        rel.set()
        self._wait_until(lambda: win._shutdown_completed)
        self.assertFalse(slow.isRunning())
        self.assertEqual(win._active_workers, [])

    def test_03_04_10_late_signals_and_new_workers_blocked_after_shutdown(self):
        win, coord = self._build_window()
        coord.startup()
        win.attendance_page.student_label.setText("Initial")
        win.sync_status_page.feedback_label.setText("InitialSync")

        win.close()
        self.assertTrue(win._shutting_down)

        # New workers/recognition blocked after shutdown begins
        self.assertFalse(win.attendance_page.on_page_entered())
        self.assertFalse(win.attendance_page.start_recognition())
        self.assertFalse(win.sync_status_page.start_sync("startup"))

        # Late signals do not update UI
        win.attendance_page._on_recognition_result(
            CoordinatorRecognitionResult(
                capture_status="OK",
                recognized=True,
                enqueued=True,
                cooldown_active=False,
                student_id=101,
                distance=0.1,
                client_event_id="evt-1",
                message="ok",
                student_name="Late Student",
                roll_number="999",
                class_name="Class 10",
                section_name="A",
                student_status="ACTIVE",
                metadata_available=True,
            )
        )
        self.assertEqual(win.attendance_page.student_label.text(), "Initial")

        win.sync_status_page._on_sync_ok("startup", {})
        self.assertEqual(win.sync_status_page.feedback_label.text(), "InitialSync")

    def test_06_closing_while_synchronization_is_active(self):
        entered = threading.Event()
        release = threading.Event()
        mode = {"slow": False}

        def handler(call: dict[str, Any]):
            if mode["slow"] and call["url"].endswith("/device/embeddings/changes"):
                entered.set()
                release.wait(timeout=3.0)
            return None

        win, coord = self._build_window(custom_handler=handler, shutdown_wait_ms=80)
        coord.startup()

        mode["slow"] = True
        self.assertTrue(win.sync_status_page.start_sync("sync_incremental"))
        self.assertTrue(entered.wait(timeout=2.0))

        # Close while sync is active -> deferred until sync thread finishes
        closed = win.close()
        self.assertFalse(closed)
        self.assertFalse(win._shutdown_completed)

        release.set()
        self._wait_until(lambda: win._shutdown_completed)

    def test_08_tab_switching_during_recognition_stops_and_restarts_cleanly(self):
        win, coord = self._build_window()
        coord.startup()

        win.navigate_to("attendance")
        w1 = win.attendance_page._worker
        self.assertIsNotNone(w1)
        self._wait_until(lambda: w1.isRunning())

        # Switch away -> stops worker & releases camera
        win.navigate_to("dashboard")
        self.assertIsNone(win.attendance_page._worker)
        self.assertFalse(w1.isRunning())
        self.assertFalse(self.fake_cap.isOpened())

        # Re-enter -> fresh worker & reopened camera without duplicate workers
        self.fake_cap = FakeVideoCapture()
        win.navigate_to("attendance")
        w2 = win.attendance_page._worker
        self.assertIsNotNone(w2)
        self.assertIsNot(w1, w2)
        self._wait_until(lambda: w2.isRunning())
        self.assertFalse(win.attendance_page.start_recognition())

        win.close()
        self.assertFalse(w2.isRunning())


if __name__ == "__main__":
    unittest.main()
