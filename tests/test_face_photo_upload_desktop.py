import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

DESKTOP_APP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from PySide6.QtWidgets import QApplication

from api.students_api import HumanNetworkError, StudentsAPI
from core.session import Session
from services.camera_service import FaceCaptureResult
from ui.registration_page import FaceRegistrationPage
from ui.workers import FaceRegistrationCaptureWorker


class TestDesktopFacePhotoUpload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        Session.token = "admin-jwt"
        Session.user = {"id": 1, "email": "admin@alpha.edu", "role": "INSTITUTE_ADMIN"}

    def tearDown(self):
        Session.clear()

    def test_worker_retains_first_ok_frame_without_overwrite(self):
        first_frame = np.full((60, 80, 3), 200, dtype=np.uint8)
        later_frame = np.zeros((60, 80, 3), dtype=np.uint8)
        emb = np.full((128,), 0.25, dtype=np.float64)

        cam = MagicMock()
        cam.is_opened.return_value = True
        call_idx = {"n": 0}

        def read_single():
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                cam.last_bgr_frame = first_frame
            else:
                # Mutate original buffer AND replace last_bgr_frame
                first_frame[:] = 0
                cam.last_bgr_frame = later_frame
            return FaceCaptureResult(status="OK", embedding=emb, face_count=1, message="OK")

        cam.read_single_face_encoding.side_effect = read_single
        cam.read_preview_frame.side_effect = lambda: cam.last_bgr_frame

        worker = FaceRegistrationCaptureWorker(
            cam, target_samples=5, capture_interval_sec=0.05, preview_interval_sec=0.02
        )
        completed = []
        failed = []
        worker.capture_completed.connect(completed.append)
        worker.capture_failed.connect(failed.append)
        worker.run()

        self.assertEqual(failed, [])
        self.assertEqual(len(completed), 1)
        self.assertIsNotNone(worker.representative_jpeg)
        self.assertTrue(worker.representative_jpeg.startswith(b"\xff\xd8"))
        worker.clear_representative_photo()
        self.assertIsNone(worker.representative_jpeg)

    def test_students_api_upload_face_photo_uses_multipart_and_auth(self):
        transport = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"message": "ok", "student_id": 7}
        transport.request.return_value = resp

        api = StudentsAPI(base_url="http://127.0.0.1:8000/api/v1", transport=transport)
        out = api.upload_face_photo(7, b"\xff\xd8\xff\xd9")

        self.assertEqual(out["student_id"], 7)
        args, kwargs = transport.request.call_args
        self.assertEqual(args[0], "POST")
        self.assertTrue(args[1].endswith("/face/student/7/photo"))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer admin-jwt"})
        self.assertIn("Content-Type", kwargs["headers"] or {}) if False else None
        self.assertNotIn("Content-Type", kwargs["headers"])
        self.assertIn("file", kwargs["files"])

    def test_students_api_upload_face_photo_forwards_through_real_requests_transport(self):
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "message": "Enrollment photograph uploaded successfully",
            "student_id": 7,
        }

        api = StudentsAPI(base_url="http://127.0.0.1:8000/api/v1")
        with patch("api.auth_api.requests.request", return_value=fake_resp) as mock_req:
            out = api.upload_face_photo(7, b"\xff\xd8\xff\xd9")

        self.assertEqual(out["student_id"], 7)
        mock_req.assert_called_once()
        _, kwargs = mock_req.call_args
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["url"], "http://127.0.0.1:8000/api/v1/face/student/7/photo")
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer admin-jwt"})
        self.assertNotIn("Content-Type", kwargs["headers"])
        self.assertEqual(kwargs["files"], {"file": ("image_1.jpg", b"\xff\xd8\xff\xd9", "image/jpeg")})
        self.assertIsNone(kwargs["json"])

    def test_registration_page_partial_failure_retry_and_buffer_clear(self):
        students_api = MagicMock()
        students_api.get_face_status.return_value = {"student_id": 11, "registered": False}
        students_api.register_face.return_value = {"message": "Face registered successfully"}
        students_api.upload_face_photo.side_effect = [
            HumanNetworkError("Temporary network drop"),
            {"message": "Enrollment photograph uploaded successfully", "student_id": 11},
        ]

        page = FaceRegistrationPage(
            students_api=students_api,
            login_controller=MagicMock(),
            camera_service=MagicMock(),
        )
        page._start_api_worker = lambda fn, on_ok, _msg: (on_ok(fn()), True)[1]
        page.preselect_student({"id": 11, "name": "Stu", "roll_number": "R-11"})
        page._on_capture_completed([0.1] * 128)
        page._captured_photo_jpeg = b"\xff\xd8\xff\xd9"

        # First submit: embedding succeeds, photo fails -> retry enabled, no full failure
        self.assertTrue(page.submit_registration())
        self.assertTrue(page._is_registered)
        self.assertIn("photograph upload failed", page.status_label.text())
        self.assertTrue(page.retry_photo_btn.isEnabled())
        self.assertEqual(students_api.register_face.call_count, 1)

        # Retry: uploads photo WITHOUT repeating register_face
        self.assertTrue(page.retry_photo_upload())
        self.assertEqual(students_api.register_face.call_count, 1)
        self.assertEqual(students_api.update_face.call_count, 0)
        self.assertEqual(students_api.upload_face_photo.call_count, 2)
        self.assertIsNone(page._captured_photo_jpeg)
        self.assertFalse(page.retry_photo_btn.isEnabled())

        # Clear samples / shutdown clears buffer
        page._captured_photo_jpeg = b"\xff\xd8\xff\xd9"
        page.clear_samples()
        self.assertIsNone(page._captured_photo_jpeg)

    def test_submit_button_visibility_labels_and_duplicate_click_prevention(self):
        students_api = MagicMock()
        students_api.get_face_status.return_value = {"student_id": 12, "registered": False}
        students_api.register_face.return_value = {"message": "Face registered successfully"}

        page = FaceRegistrationPage(
            students_api=students_api,
            login_controller=MagicMock(),
            camera_service=MagicMock(),
        )
        started_calls = []
        page._start_api_worker = lambda fn, on_ok, msg: (on_ok(fn()), True)[1]
        page.preselect_student({"id": 12, "name": "Stu 12", "roll_number": "R-12"})
        page._is_registered = False
        page._refresh_auth_and_controls()

        # 1. Disabled before 5 samples captured
        self.assertFalse(page.submit_btn.isEnabled())
        self.assertEqual(page.submit_btn.text(), "Register Face")

        # Partial progress (<5 samples) still keeps submit disabled
        page._on_capture_progress(3, 5)
        page._refresh_auth_and_controls()
        self.assertFalse(page.submit_btn.isEnabled())

        # 2. Unregistered student after 5 samples -> "Register Face" enabled
        page._on_capture_completed([0.1] * 128)
        self.assertTrue(page.submit_btn.isEnabled())
        self.assertEqual(page.submit_btn.text(), "Register Face")

        # 3. Registered student after 5 samples -> "Submit Re-registration" enabled
        page._is_registered = True
        page._refresh_auth_and_controls()
        self.assertTrue(page.submit_btn.isEnabled())
        self.assertEqual(page.submit_btn.text(), "Submit Re-registration")

        # 4 & 5. Clicking invokes submission once and duplicate click is prevented while submitting
        def fake_start(fn, on_ok, msg):
            started_calls.append((fn, on_ok, msg))
            return True

        page._start_api_worker = fake_start
        page.submit_btn.click()
        self.assertEqual(len(started_calls), 1)
        self.assertFalse(page.submit_btn.isEnabled())
        self.assertEqual(page.submit_btn.text(), "Submitting...")
        # Second click / direct call while submitting is blocked
        self.assertFalse(page.submit_registration())
        self.assertEqual(len(started_calls), 1)

    def test_submit_button_is_actually_visible_in_main_window_after_five_samples(self):
        import time
        from services.device_coordinator import CoordinatorStatus
        from ui.main_window import MainWindow

        coord = MagicMock()
        coord.get_status.return_value = CoordinatorStatus(
            ready=False, server_authorized=False, offline_mode=False, block_reason=None,
            device_status="ACTIVE", cached_embeddings=0, last_cursor=0, last_sync_at=None,
            pending_attendance=0, synced_attendance=0, terminal_rejected_attendance=0,
            camera_opened=False, last_error=None, initial_sync_complete=False,
            embedding_cache_available=False, metadata_cache_available=False,
            metadata_cursor=0, metadata_last_sync_at=None, metadata_degraded=False,
        )
        emb = np.full((128,), 0.2, dtype=np.float64)
        frame = np.full((60, 80, 3), 180, dtype=np.uint8)
        cam = MagicMock()
        cam.is_opened.return_value = True
        cam.last_bgr_frame = frame
        cam.read_preview_frame.return_value = frame
        cam.read_single_face_encoding.return_value = FaceCaptureResult("OK", emb, 1, "OK")
        coord.camera_service = cam
        coord._camera_service = cam

        win = MainWindow(coordinator=coord, enrollment_service=MagicMock())
        try:
            win.resize(1100, 720)
            win.show()
            page = win.registration_page
            page._start_api_worker = lambda fn, on_ok, msg: (on_ok(fn()), True)[1]
            page._students_api = MagicMock()
            page._students_api.list_students.return_value = [{"id": 1, "name": "Stu", "roll_number": "R-1"}]
            page._students_api.get_face_status.return_value = {"student_id": 1, "registered": True}
            win.navigate_to("registration")
            page.preselect_student({"id": 1, "name": "Stu", "roll_number": "R-1"})
            self._app.processEvents()

            self.assertTrue(page.start_capture())
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (
                page._capture_worker.isRunning() or page._captured_embedding is None
            ):
                self._app.processEvents()
                time.sleep(0.02)
            self._app.processEvents()

            btn = page.submit_btn
            self.assertTrue(btn.isVisible())
            self.assertFalse(btn.isHidden())
            self.assertTrue(btn.isEnabled())
            self.assertEqual(btn.text(), "Submit Re-registration")
            self.assertIsNotNone(btn.parentWidget())
            self.assertGreater(btn.geometry().width(), 0)
            self.assertGreaterEqual(btn.geometry().height(), 36)
            top_left_in_win = btn.mapTo(win, btn.rect().topLeft())
            self.assertTrue(win.rect().contains(top_left_in_win))
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
