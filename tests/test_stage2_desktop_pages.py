import csv
import os
import secrets
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from PySide6.QtWidgets import QApplication
from core.session import Session
from services.local_db import LocalDatabase
from ui.attendance_history_page import AttendanceHistoryPage
from ui.dashboard_page import DashboardPage
from ui.main_window import MainWindow
from ui.settings_page import SettingsPage


class _FakeAttendanceAPI:
    def list_attendance(self, **kwargs):
        return {
            "items": [
                {
                    "id": 10,
                    "student_id": 1,
                    "roll_number": "R-01",
                    "student_name": "Alice",
                    "class_id": 1,
                    "class_name": "Grade 10",
                    "section_id": 1,
                    "section_name": "A",
                    "attendance_date": datetime.now(timezone.utc).date().isoformat(),
                    "check_in_time": "2026-12-12T08:30:00Z",
                    "status": True,
                    "confidence_score": 0.94,
                }
            ],
            "total": 1,
            "page": 1,
            "limit": 100,
        }

    def get_daily_summary(self, **kwargs):
        return {
            "attendance_date": "2026-12-12",
            "timezone": "UTC",
            "total_active_students": 25,
            "present_count": 20,
            "absent_count": 5,
            "attendance_rate": 80.0,
        }


class _FakeStudentsAPI:
    def list_classes(self):
        return [{"id": 1, "name": "Grade 10"}]

    def list_sections(self, class_id=None):
        return [{"id": 1, "name": "A"}]


class _FakeAuthService:
    def __init__(self):
        self.cleared = False

    def clear_token(self):
        self.cleared = True


class _FakeCoordinator:
    def __init__(self):
        self._auth_service = _FakeAuthService()
        self.camera_service = None

    def get_status(self):
        from services.device_coordinator import CoordinatorStatus

        return CoordinatorStatus(
            ready=True,
            server_authorized=True,
            offline_mode=False,
            block_reason=None,
            device_status="ACTIVE",
            cached_embeddings=10,
            last_cursor=5,
            last_sync_at="2026-12-12T08:00:00Z",
            pending_attendance=1,
            synced_attendance=4,
            terminal_rejected_attendance=0,
            camera_opened=False,
            last_error=None,
        )

    def shutdown(self):
        pass


class TestStage2DesktopPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "stage2.db"
        self.db = LocalDatabase(self.db_path, secrets.token_bytes(32))
        self.db.initialize()
        self.db.save_device_config(
            institute_slug="demo-inst",
            institute_id=1,
            device_id=2,
            device_identifier="dev-2",
            device_name="Front Gate",
            timezone_name="UTC",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        Session.clear()

    def tearDown(self):
        Session.clear()
        self.tmpdir.cleanup()

    def test_attendance_history_combines_local_pending_and_server_confirmed_and_exports_csv(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        self.db.enqueue_attendance(
            student_id=2,
            device_event_time_utc=now_iso,
            confidence_score=0.91,
        )

        page = AttendanceHistoryPage(
            attendance_api=_FakeAttendanceAPI(),
            students_api=_FakeStudentsAPI(),
            local_db=self.db,
        )
        local_rows = page._collect_local_pending_rows(
            datetime.now(timezone.utc).date().isoformat()
        )
        self.assertEqual(len(local_rows), 1)
        self.assertEqual(local_rows[0]["source_status"], "Local Pending")

        page._on_loaded((_FakeAttendanceAPI().list_attendance(), local_rows))
        self.assertEqual(page.table.rowCount(), 2)
        self.assertEqual(page.table.item(0, 0).text(), "Local Pending")
        self.assertEqual(page.table.item(1, 0).text(), "Server Confirmed")
        self.assertEqual(page.table.item(1, 2).text(), "Alice")

        csv_out = Path(self.tmpdir.name) / "export.csv"
        written = page.export_csv(str(csv_out))
        self.assertEqual(written, str(csv_out))
        with open(csv_out, newline="", encoding="utf-8") as fp:
            rows = list(csv.reader(fp))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][0], "Local Pending")
        self.assertEqual(rows[2][0], "Server Confirmed")

    def test_dashboard_page_renders_summary_class_table_and_device_status(self):
        coord = _FakeCoordinator()
        page = DashboardPage(
            auto_load=False,
            coordinator=coord,
            attendance_api=_FakeAttendanceAPI(),
        )
        self.assertIn("Online", page.connectivity_value.text())
        self.assertIn("Pending: 1", page.sync_value.text())

        page._on_loaded(
            (
                _FakeAttendanceAPI().get_daily_summary(),
                _FakeAttendanceAPI().list_attendance(),
            )
        )
        self.assertEqual(page.students_value.text(), "25")
        self.assertEqual(page.present_absent_value.text(), "20 / 5")
        self.assertEqual(page.class_table.rowCount(), 1)
        self.assertEqual(page.class_table.item(0, 0).text(), "Grade 10")
        self.assertEqual(page.class_table.item(0, 1).text(), "1")

    def test_settings_page_displays_identity_and_preserves_offline_queue_on_disconnect(self):
        cid = self.db.enqueue_attendance(
            student_id=7,
            device_event_time_utc=datetime.now(timezone.utc).isoformat(),
        )
        Session.token = "human-jwt-secret"
        Session.user = {"email": "admin@demo.edu"}

        coord = _FakeCoordinator()
        page = SettingsPage(
            coordinator=coord,
            local_db=self.db,
            api_base_url="http://127.0.0.1:8000/api/v1",
        )
        self.assertEqual(page.device_name_value.text(), "Front Gate")
        self.assertIn("demo-inst", page.institute_value.text())
        self.assertEqual(page.api_server_value.text(), "http://127.0.0.1:8000/api/v1")
        self.assertIn("admin@demo.edu", page.admin_session_value.text())

        self.assertTrue(page.disconnect_device(confirm=False))
        self.assertTrue(coord._auth_service.cleared)
        self.assertIsNone(Session.token)

        # Offline attendance queue must remain intact
        pending = self.db.get_pending_attendance()
        self.assertEqual([r["client_event_id"] for r in pending], [cid])

    def test_main_window_navigates_all_8_pages_cleanly(self):
        win = MainWindow(local_db=self.db, enable_periodic_sync=False)
        for key in (
            "dashboard",
            "attendance",
            "students",
            "registration",
            "history",
            "sync_status",
            "device_setup",
            "settings",
        ):
            win.navigate_to(key)
        win.close()


if __name__ == "__main__":
    unittest.main()
