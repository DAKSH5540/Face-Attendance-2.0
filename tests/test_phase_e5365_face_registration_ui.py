import json
import os
import sys
import unittest
from pathlib import Path
from typing import Union

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from api.students_api import StudentsAPI
from core.session import Session
from services.camera_service import CameraService, FaceCaptureResult
from ui.main_window import MainWindow
from ui.registration_page import FaceRegistrationPage
from ui.workers import FaceRegistrationCaptureWorker, average_face_embeddings


class _FakeResponse:
    def __init__(self, status_code: int, payload: Union[dict, list]):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _CallbackTransport:
    def __init__(self, fn):
        self._fn = fn
        self.calls: list[dict] = []

    def request(self, method: str, url: str, *, json=None, headers=None, params=None, timeout: float = 15.0):
        self.calls.append(
            {"method": method, "url": url, "json": json, "headers": headers, "params": params}
        )
        return self._fn(method, url, json, headers, params)


class _ScriptedCameraService(CameraService):
    def __init__(self, scripted_results: list[FaceCaptureResult]) -> None:
        super().__init__()
        self._scripted = list(scripted_results)
        self._opened = False
        self.release_calls = 0
        self._last_bgr_frame = np.zeros((20, 20, 3), dtype=np.uint8)

    def is_opened(self) -> bool:
        return self._opened

    def open(self) -> None:
        self._opened = True

    def release(self) -> None:
        self._opened = False
        self.release_calls += 1

    def read_preview_frame(self) -> np.ndarray:
        return self._last_bgr_frame

    def read_single_face_encoding(self) -> FaceCaptureResult:
        if self._scripted:
            return self._scripted.pop(0)
        return FaceCaptureResult(
            status="OK",
            embedding=np.full(128, 0.1, dtype=np.float64),
            face_count=1,
            message="Face captured",
        )


def _pump_events_until(predicate, *, timeout_sec: float = 4.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bool(predicate())


class FaceRegistrationUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        Session.clear()

    def tearDown(self) -> None:
        Session.clear()

    def _sign_in_admin(self) -> None:
        Session.set(
            "human-admin-jwt",
            {"id": 1, "email": "admin@lpu.edu", "institute_id": 1, "role": "INSTITUTE_ADMIN"},
        )

    def test_01_02_average_embedding_calculation_and_validation(self) -> None:
        samples = [np.full(128, float(i + 1), dtype=np.float64) for i in range(5)]
        mean_vec = average_face_embeddings(samples)
        self.assertEqual(len(mean_vec), 128)
        self.assertAlmostEqual(mean_vec[0], 3.0)

        with self.assertRaises(ValueError):
            average_face_embeddings([])
        with self.assertRaises(ValueError):
            average_face_embeddings([np.full(127, 0.1)])
        with self.assertRaises(ValueError):
            average_face_embeddings([np.full(512, 0.1)])
        bad_nan = np.full(128, 0.1)
        bad_nan[5] = float("nan")
        with self.assertRaises(ValueError):
            average_face_embeddings([bad_nan])
        bad_inf = np.full(128, 0.1)
        bad_inf[10] = float("inf")
        with self.assertRaises(ValueError):
            average_face_embeddings([bad_inf])

    def test_03_04_worker_rejects_no_face_and_multiple_faces_then_captures_five(self) -> None:
        v1 = np.full(128, 0.2, dtype=np.float64)
        v2 = np.full(128, 0.4, dtype=np.float64)
        script = [
            FaceCaptureResult(status="NO_FACE", embedding=None, face_count=0, message="No face detected"),
            FaceCaptureResult(status="MULTIPLE_FACES", embedding=None, face_count=2, message="Multiple faces detected"),
            FaceCaptureResult(status="OK", embedding=v1, face_count=1, message="Face captured"),
            FaceCaptureResult(status="OK", embedding=v2, face_count=1, message="Face captured"),
            FaceCaptureResult(status="OK", embedding=v1, face_count=1, message="Face captured"),
            FaceCaptureResult(status="OK", embedding=v2, face_count=1, message="Face captured"),
            FaceCaptureResult(status="OK", embedding=v1, face_count=1, message="Face captured"),
        ]
        cam = _ScriptedCameraService(script)
        worker = FaceRegistrationCaptureWorker(
            cam, target_samples=5, capture_interval_sec=0.05, preview_interval_sec=0.02
        )
        warnings: list[str] = []
        progress: list[tuple[int, int]] = []
        completed: list[list[float]] = []

        worker.validation_warning.connect(warnings.append)
        worker.progress_updated.connect(lambda c, t: progress.append((c, t)))
        worker.capture_completed.connect(completed.append)

        worker.start()
        self.assertTrue(worker.wait(4000))
        QCoreApplication.processEvents()

        self.assertEqual(warnings, ["No face detected", "Multiple faces detected"])
        self.assertEqual(progress, [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)])
        self.assertEqual(len(completed), 1)
        self.assertEqual(len(completed[0]), 128)
        self.assertAlmostEqual(completed[0][0], (0.2 * 3 + 0.4 * 2) / 5.0)
        self.assertFalse(cam.is_opened())
        self.assertGreaterEqual(cam.release_calls, 1)

    def test_05_06_registration_vs_reregistration_and_auth_requirement(self) -> None:
        reg_state = {"registered": False}
        students = [{"id": 9, "roll_number": "R-009", "name": "Test Student", "status": "ACTIVE"}]

        def handler(method, url, json_body, headers, params):
            self.assertEqual(headers["Authorization"], "Bearer human-admin-jwt")
            if method == "GET" and url.endswith("/students"):
                return _FakeResponse(200, students)
            if method == "GET" and url.endswith("/face/student/9"):
                return _FakeResponse(200, {"student_id": 9, "registered": reg_state["registered"]})
            if method == "POST" and url.endswith("/face/register"):
                self.assertEqual(len(json.loads(json_body["embedding"])), 128)
                self.assertEqual(json_body["model_version"], "dlib-128d")
                reg_state["registered"] = True
                return _FakeResponse(200, {"message": "Face registered successfully"})
            if method == "PUT" and url.endswith("/face/student/9"):
                self.assertEqual(len(json.loads(json_body["embedding"])), 128)
                return _FakeResponse(200, {"message": "Face re-registered successfully"})
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        api = StudentsAPI(base_url="http://test/api/v1", transport=transport)
        cam = _ScriptedCameraService([])
        page = FaceRegistrationPage(students_api=api, camera_service=cam)
        try:
            # Unauthenticated -> controls disabled
            self.assertFalse(page.start_camera_btn.isEnabled())
            self.assertFalse(page.submit_btn.isEnabled())

            # Sign in -> load students -> Not Registered -> POST /face/register
            self._sign_in_admin()
            page.on_page_entered()
            self.assertTrue(
                _pump_events_until(
                    lambda: page.reg_status_label.text() == "Face Status: Not Registered"
                )
            )
            self.assertEqual(page.submit_btn.text(), "Register Face")

            page._on_capture_completed([0.1] * 128)
            self.assertTrue(page.submit_btn.isEnabled())
            self.assertTrue(page.submit_registration())
            self.assertTrue(
                _pump_events_until(
                    lambda: page.reg_status_label.text() == "Face Status: Registered"
                )
            )
            self.assertEqual(page.submit_btn.text(), "Re-register Face")

            # Re-register -> PUT /face/student/9
            page._on_capture_completed([0.2] * 128)
            self.assertTrue(page.submit_registration())
            self.assertTrue(
                _pump_events_until(
                    lambda: "re-registered" in page.status_label.text().lower()
                )
            )
        finally:
            page.close()

    def test_07_08_09_student_preselection_camera_release_on_nav_and_shutdown(self) -> None:
        self._sign_in_admin()
        students = [{"id": 9, "roll_number": "R-009", "name": "Test Student", "class_id": 1, "section_id": 10, "status": "ACTIVE"}]

        def handler(method, url, json_body, headers, params):
            if url.endswith("/classes"):
                return _FakeResponse(200, [{"id": 1, "name": "10"}])
            if url.endswith("/sections"):
                return _FakeResponse(200, [{"id": 10, "class_id": 1, "name": "A"}])
            if url.endswith("/students"):
                return _FakeResponse(200, students)
            if url.endswith("/face/student/9"):
                return _FakeResponse(200, {"student_id": 9, "registered": False})
            return _FakeResponse(404, {"detail": "unexpected"})

        api = StudentsAPI(base_url="http://test/api/v1", transport=_CallbackTransport(handler))
        cam = _ScriptedCameraService([])
        win = MainWindow(
            camera_service=cam,
            students_api=api,
            enable_periodic_sync=False,
        )
        try:
            self.assertIn("registration", win._nav_buttons)
            win.navigate_to("students")
            self.assertTrue(_pump_events_until(lambda: win.students_page.table.rowCount() == 1))
            win.students_page.table.selectRow(0)
            win.students_page._on_register_face_clicked()

            self.assertEqual(win.stack.currentWidget(), win.registration_page)
            self.assertEqual(win.registration_page._selected_student["id"], 9)
            self.assertTrue(
                _pump_events_until(
                    lambda: win.registration_page.reg_status_label.text() == "Face Status: Not Registered"
                )
            )

            # Navigating away from registration releases shared camera
            cam.open()
            self.assertTrue(cam.is_opened())
            win.navigate_to("dashboard")
            self.assertFalse(cam.is_opened())
        finally:
            win.close()
        self.assertFalse(cam.is_opened())


if __name__ == "__main__":
    unittest.main()
