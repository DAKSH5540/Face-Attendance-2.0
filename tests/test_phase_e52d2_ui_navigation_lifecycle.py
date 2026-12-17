import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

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
from services.device_coordinator import DeviceCoordinator  # noqa: E402
from services.device_enrollment_service import DeviceEnrollmentService  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.workers import SyncWorker  # noqa: E402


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
    def __init__(self, handler: Optional[Callable[[dict[str, Any]], Any]] = None) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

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
        call = {"method": method, "url": url, "params": params, "json": json, "headers": headers}
        self.calls.append(call)
        if self._handler is None:
            raise AssertionError(f"Unexpected HTTP call: {url}")
        res = self._handler(call)
        if isinstance(res, Exception):
            raise res
        return res


class FakeVideoCapture:
    def __init__(self) -> None:
        self._opened = True
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self):
        return False, None

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class _SlowWorker(QThread):
    def __init__(self, release_event: threading.Event) -> None:
        super().__init__()
        self._release_event = release_event

    def run(self) -> None:
        self._release_event.wait(timeout=2.0)


class TestPhaseE52d2UiNavigationLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "ui_test.db"
        self.cred_store = MockCredentialStore()
        key = self.cred_store.get_or_create_db_key("lpu", "cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=key)
        self.local_db.initialize()
        self.fake_cap = FakeVideoCapture()
        self.cam_opened_count = 0

    def tearDown(self):
        self.tmpdir.cleanup()

    def _build_window(self, handler: Optional[Callable[[dict[str, Any]], Any]] = None):
        transport = ScriptedTransport(handler)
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
        rec = LocalRecognitionService(local_db=self.local_db)

        def cap_factory(_idx: int):
            self.cam_opened_count += 1
            return self.fake_cap

        cam = CameraService(capture_factory=cap_factory)
        coord = DeviceCoordinator(
            local_db=self.local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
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
        )
        return win, coord, transport

    def test_01_02_03_04_mainwindow_di_navigation_and_no_camera_or_http_on_startup(self):
        win, coord, transport = self._build_window()
        self.assertEqual(self.cam_opened_count, 0)
        self.assertEqual(len(transport.calls), 0)
        self.assertEqual(win.stack.count(), len(win.NAV_ITEMS))

        for key in ("dashboard", "attendance", "history", "sync_status", "device_setup", "settings"):
            win.navigate_to(key)
            self.assertEqual(win.stack.currentIndex(), win._page_indices[key])
            for btn_key, btn in win._nav_buttons.items():
                self.assertEqual(btn.isChecked(), btn_key == key)

        with self.assertRaises(ValueError):
            win.navigate_to("nonexistent")
        win.close()

    def test_05_device_setup_validation_and_secret_provisioning(self):
        win, _coord, _transport = self._build_window()
        setup = win.device_setup_page

        # Empty validation
        setup.submit_enrollment()
        self.assertEqual(setup.enroll_feedback_label.text(), "Institute slug is required.")

        setup.institute_slug_input.setText("lpu")
        setup.submit_enrollment()
        self.assertEqual(setup.enroll_feedback_label.text(), "Device identifier is required.")

        setup.device_identifier_input.setText("cam-01")
        setup.submit_enrollment()
        self.assertEqual(setup.enroll_feedback_label.text(), "Device name is required.")

        setup.device_name_input.setText("Gate Cam")
        setup.submit_enrollment()
        self.assertEqual(setup.enroll_feedback_label.text(), "Enrollment code is required.")

        # Provision secret requires enrolled device_config
        setup.device_secret_input.setText("secret-xyz")
        setup.submit_provisioned_secret()
        self.assertIn("Enroll the device", setup.secret_feedback_label.text())

        # Once enrolled config exists, secret provisioning stores into CredentialStore
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="PENDING",
        )
        setup.device_secret_input.setText("secret-xyz")
        setup.submit_provisioned_secret()
        self.assertEqual(self.cred_store.get_device_secret("lpu", "cam-01"), "secret-xyz")
        self.assertEqual(setup.device_secret_input.text(), "")
        win.close()

    def test_06_sync_status_page_displays_local_and_coordinator_state(self):
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at="2026-12-11T10:00:00+00:00",
        )
        self.local_db.save_sync_cursor("dlib-128d", 25)
        self.local_db.enqueue_attendance(
            student_id=101,
            device_event_time_utc="2026-12-11T10:05:00+00:00",
        )

        win, _coord, _transport = self._build_window()
        win.navigate_to("sync_status")
        page = win.sync_status_page

        self.assertEqual(page.device_status_value.text(), "ACTIVE")
        self.assertIn("lpu", page.institute_value.text())
        self.assertEqual(page.last_sync_value.text(), "2026-12-11T10:00:00+00:00")
        self.assertEqual(page.cursor_value.text(), "25")
        self.assertEqual(page.pending_attendance_value.text(), "1")
        win.close()

    def test_07_08_sync_worker_signaling_and_duplicate_prevention(self):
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
        self.cred_store.set_device_secret("lpu", "cam-01", "secret-xyz")

        entered = threading.Event()
        release = threading.Event()

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                entered.set()
                release.wait(timeout=3.0)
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
            if call["url"].endswith("/device/me"):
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
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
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
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        win, coord, _transport = self._build_window(handler)
        page = win.sync_status_page

        # Start first sync
        started = page.start_sync("startup")
        self.assertTrue(started)
        self.assertTrue(entered.wait(timeout=2.0))

        # Duplicate concurrent sync must be prevented
        self.assertFalse(page.start_sync("sync_incremental"))
        self.assertIn("already running", page.feedback_label.text())

        release.set()
        page._active_worker.wait(3000)
        self.app.processEvents()
        self.assertTrue(coord.get_status().ready)

        # Verify SyncWorker failure signal on missing device_config
        empty_db = LocalDatabase(
            db_path=Path(self.tmpdir.name) / "empty.db",
            encryption_key=os.urandom(32),
        )
        empty_db.initialize()
        auth_e = DeviceAuthService(local_db=empty_db, credential_store=self.cred_store)
        coord_e = DeviceCoordinator(
            local_db=empty_db,
            auth_service=auth_e,
            embedding_sync_service=EmbeddingSyncService(local_db=empty_db, auth_service=auth_e),
            attendance_sync_service=AttendanceSyncService(local_db=empty_db, auth_service=auth_e),
            recognition_service=LocalRecognitionService(local_db=empty_db),
            camera_service=CameraService(),
        )
        w_fail = SyncWorker(coord_e, "startup")
        failed_events: list[tuple[str, str, str]] = []
        w_fail.failed.connect(lambda op, code, msg: failed_events.append((op, code, msg)))
        w_fail.start()
        w_fail.wait(3000)
        self.app.processEvents()
        self.assertEqual(len(failed_events), 1)
        self.assertEqual(failed_events[0][0], "startup")
        self.assertEqual(failed_events[0][1], "AUTH_INVALID")
        win.close()

    def test_09_safe_shutdown_stops_workers_and_releases_coordinator(self):
        win, coord, _transport = self._build_window()
        rel = threading.Event()
        slow = _SlowWorker(rel)
        win.register_worker(slow)
        slow.start()
        rel.set()
        win.close()
        self.assertFalse(slow.isRunning())
        self.assertFalse(coord.get_status().ready)

    def test_10_existing_login_and_dashboard_import_compatibility(self):
        import main  # noqa: F401
        from controllers.dashboard_controller import DashboardController  # noqa: F401
        from controllers.login_controller import LoginController  # noqa: F401
        from ui.dashboard_page import DashboardPage  # noqa: F401
        from ui.login_window import LoginWindow  # noqa: F401

        login_win = LoginWindow()
        dash_page = DashboardPage(auto_load=False)
        self.assertIsNotNone(login_win)
        self.assertIsNotNone(dash_page)
        login_win.close()
        dash_page.close()


if __name__ == "__main__":
    unittest.main()
