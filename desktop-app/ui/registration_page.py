import json
from typing import Any, Callable, Optional

from api.students_api import HumanAuthRequiredError, StudentsAPI
from controllers.login_controller import LoginController
from core.session import Session
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from services.camera_service import CameraService
from ui.login_window import AdminLoginDialog
from ui.workers import FaceRegistrationCaptureWorker, HumanApiWorker


class FaceRegistrationPage(QWidget):
    """Face registration page reusing StudentsAPI, CameraService, and human Session."""

    TARGET_SAMPLES = 5

    def __init__(
        self,
        *,
        students_api: Optional[StudentsAPI] = None,
        camera_service: Optional[CameraService] = None,
        login_controller: Optional[LoginController] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._students_api = students_api or StudentsAPI()
        self._camera_service = camera_service
        self._login_controller = login_controller or LoginController()
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn

        self._api_worker: Optional[HumanApiWorker] = None
        self._capture_worker: Optional[FaceRegistrationCaptureWorker] = None
        self._shutting_down: bool = False

        self._students: list[dict[str, Any]] = []
        self._selected_student: Optional[dict[str, Any]] = None
        self._is_registered: Optional[bool] = None
        self._captured_sample_count: int = 0
        self._captured_embedding: Optional[list[float]] = None
        self._captured_photo_jpeg: Optional[bytes] = None
        self._pending_photo_student_id: Optional[int] = None
        self._submitting: bool = False

        self._build_ui()
        self._refresh_auth_and_controls()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)

        # ── Header + Auth Bar ──────────────────────────────────────────────────
        header = QHBoxLayout()
        title = QLabel("Face Registration")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        header.addWidget(title)
        header.addStretch()

        self.auth_status_label = QLabel("Admin: Not Signed In")
        header.addWidget(self.auth_status_label)
        self.auth_btn = QPushButton("Sign In")
        self.auth_btn.clicked.connect(self._on_auth_btn_clicked)
        header.addWidget(self.auth_btn)
        layout.addLayout(header)

        # ── Student Selector ───────────────────────────────────────────────────
        selector_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search student by name or roll number...")
        self.search_input.returnPressed.connect(self.load_students)
        selector_row.addWidget(self.search_input, stretch=2)

        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self.load_students)
        selector_row.addWidget(self.search_btn)

        self.student_combo = QComboBox()
        self.student_combo.currentIndexChanged.connect(self._on_student_selected)
        selector_row.addWidget(self.student_combo, stretch=2)
        layout.addLayout(selector_row)

        # ── Body: Preview + Details/Controls ───────────────────────────────────
        body = QHBoxLayout()
        body.setSpacing(20)

        preview_frame = QFrame()
        preview_frame.setFrameShape(QFrame.Shape.StyledPanel)
        preview_layout = QVBoxLayout(preview_frame)
        self.preview_label = QLabel("Camera Inactive")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(440, 320)
        self.preview_label.setStyleSheet(
            "background-color: #0f172a; color: #cbd5e1; border-radius: 8px;"
        )
        preview_layout.addWidget(self.preview_label)
        body.addWidget(preview_frame, stretch=3)

        panel = QFrame()
        panel.setFrameShape(QFrame.Shape.StyledPanel)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        panel_layout.setSpacing(12)

        self.student_details_label = QLabel("No student selected.")
        self.student_details_label.setWordWrap(True)
        panel_layout.addWidget(self.student_details_label)

        self.reg_status_label = QLabel("Face Status: Unknown")
        self.reg_status_label.setStyleSheet("font-weight: bold;")
        panel_layout.addWidget(self.reg_status_label)

        self.progress_label = QLabel(f"Samples: 0 / {self.TARGET_SAMPLES}")
        panel_layout.addWidget(self.progress_label)

        self.start_camera_btn = QPushButton("Start Camera & Capture (5 Samples)")
        self.start_camera_btn.clicked.connect(self.start_capture)
        panel_layout.addWidget(self.start_camera_btn)

        self.stop_camera_btn = QPushButton("Stop Camera")
        self.stop_camera_btn.clicked.connect(lambda: self.stop_camera())
        self.stop_camera_btn.setEnabled(False)
        panel_layout.addWidget(self.stop_camera_btn)

        self.clear_samples_btn = QPushButton("Clear Samples")
        self.clear_samples_btn.clicked.connect(self.clear_samples)
        panel_layout.addWidget(self.clear_samples_btn)

        self.submit_btn = QPushButton("Register Face")
        self.submit_btn.setMinimumHeight(36)
        self.submit_btn.setStyleSheet(
            "QPushButton { background-color: #2563eb; color: #ffffff; font-weight: bold; border: 1px solid #1d4ed8; border-radius: 6px; padding: 6px 12px; }"
            "QPushButton:hover { background-color: #1d4ed8; }"
            "QPushButton:disabled { background-color: #cbd5e1; color: #64748b; border: 1px solid #94a3b8; }"
        )
        self.submit_btn.clicked.connect(self.submit_registration)
        panel_layout.addWidget(self.submit_btn)

        self.retry_photo_btn = QPushButton("Retry Photo Upload")
        self.retry_photo_btn.clicked.connect(self.retry_photo_upload)
        self.retry_photo_btn.setVisible(False)
        self.retry_photo_btn.setEnabled(False)
        panel_layout.addWidget(self.retry_photo_btn)

        self.status_label = QLabel("Sign in as an Institute Admin to register student faces.")
        self.status_label.setWordWrap(True)
        panel_layout.addWidget(self.status_label)

        panel_layout.addStretch()
        body.addWidget(panel, stretch=2)
        layout.addLayout(body, stretch=1)

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        self._captured_photo_jpeg = None
        self._pending_photo_student_id = None
        self.stop_camera(wait_ms=1500)
        for worker in (self._api_worker, self._capture_worker):
            if worker is not None:
                for sig_name in (
                    "finished_ok",
                    "failed",
                    "frame_ready",
                    "progress_updated",
                    "validation_warning",
                    "capture_completed",
                    "capture_failed",
                ):
                    sig = getattr(worker, sig_name, None)
                    if sig is not None:
                        try:
                            sig.disconnect()
                        except (RuntimeError, TypeError):
                            pass

    def _refresh_auth_and_controls(self) -> None:
        is_auth = Session.is_authenticated()
        is_admin = is_auth and (Session.user or {}).get("role") == "INSTITUTE_ADMIN"
        if is_auth and Session.user:
            self.auth_status_label.setText(
                f"Signed in: {Session.user.get('email')} ({Session.user.get('role')})"
            )
            self.auth_btn.setText("Sign Out")
        else:
            self.auth_status_label.setText("Admin: Not Signed In")
            self.auth_btn.setText("Sign In")

        capturing = self._capture_worker is not None and self._capture_worker.isRunning()
        submitting = self._submitting
        has_student = self._selected_student is not None
        has_five_samples = self._captured_sample_count == self.TARGET_SAMPLES
        has_embedding = (
            isinstance(self._captured_embedding, list)
            and len(self._captured_embedding) == 128
        )
        ready_to_submit = has_student and has_five_samples and has_embedding
        can_retry_photo = (
            is_admin
            and not capturing
            and not submitting
            and self._pending_photo_student_id is not None
            and self._captured_photo_jpeg is not None
        )

        self.search_btn.setEnabled(is_auth)
        self.student_combo.setEnabled(is_auth)
        self.start_camera_btn.setEnabled(
            is_admin and has_student and not capturing and not submitting and self._camera_service is not None
        )
        self.stop_camera_btn.setEnabled(capturing)
        self.clear_samples_btn.setEnabled(is_admin and not capturing and not submitting)
        self.submit_btn.setEnabled(
            is_admin and ready_to_submit and not capturing and not submitting
        )
        if submitting and ready_to_submit:
            self.submit_btn.setText("Submitting...")
        elif self._is_registered and ready_to_submit:
            self.submit_btn.setText("Submit Re-registration")
        elif self._is_registered:
            self.submit_btn.setText("Re-register Face")
        else:
            self.submit_btn.setText("Register Face")
        self.retry_photo_btn.setVisible(can_retry_photo)
        self.retry_photo_btn.setEnabled(can_retry_photo)

    def on_page_entered(self) -> None:
        self._refresh_auth_and_controls()
        if Session.is_authenticated() and not self._students:
            self.load_students()
        elif not Session.is_authenticated():
            self.status_label.setText("Sign in as an Institute Admin to register student faces.")

    def preselect_student(self, student: dict[str, Any]) -> None:
        """Select a student passed from StudentsPage and fetch registration status."""
        self.clear_samples()
        self._selected_student = dict(student)
        sid = student.get("id")
        if sid is not None:
            self.student_combo.blockSignals(True)
            try:
                idx = self.student_combo.findData(sid)
                if idx < 0:
                    label = f"{student.get('roll_number', '')} — {student.get('name', '')}".strip(" —")
                    self._students.append(dict(student))
                    self.student_combo.addItem(label, sid)
                    idx = self.student_combo.findData(sid)
                if idx >= 0:
                    self.student_combo.setCurrentIndex(idx)
            finally:
                self.student_combo.blockSignals(False)
        self._update_student_details()
        self.refresh_face_status()
        self._refresh_auth_and_controls()

    def _on_auth_btn_clicked(self) -> None:
        if Session.is_authenticated():
            self.stop_camera()
            self._login_controller.logout()
            self._students = []
            self._selected_student = None
            self._is_registered = None
            self.student_combo.clear()
            self.clear_samples()
            self._update_student_details()
            self._refresh_auth_and_controls()
            self.status_label.setText("Signed out. Sign in to register faces.")
            return

        dlg = AdminLoginDialog(
            login_controller=self._login_controller,
            register_worker_fn=self._register_worker_fn,
            is_shutting_down_fn=self._is_shutting_down_fn,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and Session.is_authenticated():
            self._refresh_auth_and_controls()
            self.load_students()

    def _start_api_worker(
        self,
        fn: Callable[[], Any],
        on_ok: Callable[[Any], None],
        loading_msg: str,
    ) -> bool:
        if self._is_shutting_down():
            return False
        if self._api_worker is not None and self._api_worker.isRunning():
            return False
        self.status_label.setText(loading_msg)
        worker = HumanApiWorker(fn, parent=self)
        self._api_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(lambda res: self._on_api_ok(res, on_ok))
        worker.failed.connect(self._on_api_failed)
        worker.start()
        self._refresh_auth_and_controls()
        return True

    def _on_api_ok(self, result: Any, callback: Callable[[Any], None]) -> None:
        if self._is_shutting_down():
            return
        if self._api_worker is not None and not self._api_worker.isRunning():
            self._api_worker = None
        self._submitting = False
        callback(result)

    def _on_api_failed(self, code: str, message: str) -> None:
        if self._is_shutting_down():
            return
        if self._api_worker is not None and not self._api_worker.isRunning():
            self._api_worker = None
        self._submitting = False
        if code == HumanAuthRequiredError.__name__ or not Session.is_authenticated():
            Session.clear()
            self._refresh_auth_and_controls()
            self.status_label.setText(f"Authentication required: {message}")
            return
        self._refresh_auth_and_controls()
        self.status_label.setText(f"Error: {message}")

    def load_students(self) -> bool:
        if not Session.is_authenticated():
            self._refresh_auth_and_controls()
            return False
        search = self.search_input.text().strip() or None
        return self._start_api_worker(
            lambda: self._students_api.list_students(search=search, page=1, limit=50),
            self._on_students_loaded,
            "Loading students...",
        )

    def _on_students_loaded(self, students: list[dict[str, Any]]) -> None:
        prev_id = self._selected_student.get("id") if self._selected_student else None
        self._students = students
        self.student_combo.blockSignals(True)
        self.student_combo.clear()
        for st in students:
            label = f"{st.get('roll_number', '')} — {st.get('name', '')}".strip(" —")
            self.student_combo.addItem(label, st.get("id"))
        if prev_id is not None:
            idx = self.student_combo.findData(prev_id)
            if idx >= 0:
                self.student_combo.setCurrentIndex(idx)
        self.student_combo.blockSignals(False)

        self._on_student_selected()
        self.status_label.setText(f"Loaded {len(students)} student(s).")

    def _on_student_selected(self) -> None:
        sid = self.student_combo.currentData()
        self._selected_student = next((s for s in self._students if s.get("id") == sid), None)
        self.clear_samples()
        self._update_student_details()
        self.refresh_face_status()
        self._refresh_auth_and_controls()

    def _update_student_details(self) -> None:
        if self._selected_student is None:
            self.student_details_label.setText("No student selected.")
            self.reg_status_label.setText("Face Status: Unknown")
            return
        st = self._selected_student
        self.student_details_label.setText(
            f"Student: {st.get('name')} (ID: {st.get('id')}, Roll: {st.get('roll_number')}, Status: {st.get('status', 'ACTIVE')})"
        )

    def refresh_face_status(self) -> bool:
        if not Session.is_authenticated() or self._selected_student is None:
            return False
        sid = int(self._selected_student["id"])
        return self._start_api_worker(
            lambda: self._students_api.get_face_status(sid),
            self._on_face_status_loaded,
            "Checking face registration status...",
        )

    def _on_face_status_loaded(self, data: dict[str, Any]) -> None:
        registered = bool(data.get("registered"))
        self._is_registered = registered
        self.reg_status_label.setText(
            "Face Status: Registered" if registered else "Face Status: Not Registered"
        )
        self._refresh_auth_and_controls()
        self.status_label.setText("Ready to capture face samples.")

    def start_capture(self) -> bool:
        if self._is_shutting_down():
            return False
        if not Session.is_authenticated() or (Session.user or {}).get("role") != "INSTITUTE_ADMIN":
            self.status_label.setText("Institute Admin sign-in is required.")
            return False
        if self._selected_student is None:
            self.status_label.setText("Select a student first.")
            return False
        if self._camera_service is None:
            self.status_label.setText("Camera service is unavailable.")
            return False
        if self._capture_worker is not None and self._capture_worker.isRunning():
            return False

        self.clear_samples()
        worker = FaceRegistrationCaptureWorker(
            self._camera_service,
            target_samples=self.TARGET_SAMPLES,
            parent=self,
        )
        self._capture_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.frame_ready.connect(self._on_frame_ready)
        worker.progress_updated.connect(self._on_capture_progress)
        worker.validation_warning.connect(self._on_validation_warning)
        worker.capture_completed.connect(self._on_capture_completed)
        worker.capture_failed.connect(self._on_capture_failed)
        worker.finished.connect(self._refresh_auth_and_controls)
        worker.start()
        self._refresh_auth_and_controls()
        self.status_label.setText("Camera started. Look at the camera to capture 5 samples...")
        return True

    def stop_camera(self, wait_ms: int = 2000) -> None:
        worker = self._capture_worker
        if worker is not None and worker.isRunning():
            worker.stop()
            worker.quit()
            worker.wait(wait_ms)
        if worker is not None and self._captured_embedding is None:
            worker.clear_representative_photo()
            self._captured_photo_jpeg = None
        if self._camera_service is not None:
            self._camera_service.release()
        self.preview_label.setText("Camera Inactive")
        self._refresh_auth_and_controls()

    def clear_samples(self) -> None:
        self._captured_sample_count = 0
        self._captured_embedding = None
        self._captured_photo_jpeg = None
        self._pending_photo_student_id = None
        if self._capture_worker is not None:
            self._capture_worker.clear_representative_photo()
        self.progress_label.setText(f"Samples: 0 / {self.TARGET_SAMPLES}")
        self._refresh_auth_and_controls()

    def _on_frame_ready(self, qimage: QImage) -> None:
        if self._is_shutting_down():
            return
        pix = QPixmap.fromImage(qimage)
        self.preview_label.setPixmap(
            pix.scaled(
                self.preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _on_capture_progress(self, captured: int, target: int) -> None:
        if self._is_shutting_down():
            return
        self._captured_sample_count = int(captured)
        self.progress_label.setText(f"Samples: {captured} / {target}")

    def _on_validation_warning(self, message: str) -> None:
        if self._is_shutting_down():
            return
        self.status_label.setText(f"Capture waiting: {message}")

    def _on_capture_completed(self, embedding: list[float]) -> None:
        if self._is_shutting_down():
            return
        self._captured_sample_count = self.TARGET_SAMPLES
        self._captured_embedding = embedding
        self._pending_photo_student_id = None
        if self._capture_worker is not None:
            self._captured_photo_jpeg = self._capture_worker.representative_jpeg
            self._capture_worker.clear_representative_photo()
        else:
            self._captured_photo_jpeg = None
        self.preview_label.setText("Capture Complete")
        self.status_label.setText("5 samples captured and averaged (128D). Ready to submit.")
        self._refresh_auth_and_controls()

    def _on_capture_failed(self, message: str) -> None:
        if self._is_shutting_down():
            return
        self._captured_sample_count = 0
        self._captured_photo_jpeg = None
        if self._capture_worker is not None:
            self._capture_worker.clear_representative_photo()
        self.preview_label.setText("Camera Error")
        self.status_label.setText(f"Camera error: {message}")
        self._refresh_auth_and_controls()

    def submit_registration(self) -> bool:
        if self._submitting or (self._api_worker is not None and self._api_worker.isRunning()):
            return False
        if not Session.is_authenticated():
            self._refresh_auth_and_controls()
            self.status_label.setText("Authentication required.")
            return False
        if self._selected_student is None:
            self.status_label.setText("Select a student first.")
            return False
        if self._captured_sample_count != self.TARGET_SAMPLES or self._captured_embedding is None:
            self.status_label.setText("Capture 5 face samples before submitting.")
            return False

        sid = int(self._selected_student["id"])
        emb_json = json.dumps(self._captured_embedding)
        is_update = bool(self._is_registered)
        photo_bytes = self._captured_photo_jpeg
        self._submitting = True
        self._refresh_auth_and_controls()

        def _submit():
            if is_update:
                reg_resp = self._students_api.update_face(
                    sid,
                    embedding=emb_json,
                    image_count=self.TARGET_SAMPLES,
                    model_version="dlib-128d",
                )
            else:
                reg_resp = self._students_api.register_face(
                    student_id=sid,
                    embedding=emb_json,
                    image_count=self.TARGET_SAMPLES,
                    model_version="dlib-128d",
                )

            if not photo_bytes:
                return {
                    "embedding_saved": True,
                    "student_id": sid,
                    "photo_uploaded": False,
                    "photo_error": None,
                    "message": reg_resp.get("message") or "Face registered successfully.",
                }

            try:
                self._students_api.upload_face_photo(sid, photo_bytes)
                return {
                    "embedding_saved": True,
                    "student_id": sid,
                    "photo_uploaded": True,
                    "photo_error": None,
                    "message": "Face registration successful and photograph uploaded.",
                }
            except Exception as exc:
                return {
                    "embedding_saved": True,
                    "student_id": sid,
                    "photo_uploaded": False,
                    "photo_error": str(exc),
                    "message": f"Face registration successful, but photograph upload failed: {exc}",
                }

        return self._start_api_worker(
            _submit,
            self._on_registration_submitted,
            "Re-registering face..." if is_update else "Registering face...",
        )

    def retry_photo_upload(self) -> bool:
        if not Session.is_authenticated():
            self._refresh_auth_and_controls()
            self.status_label.setText("Authentication required.")
            return False
        if self._pending_photo_student_id is None or not self._captured_photo_jpeg:
            self.status_label.setText("No pending photograph to upload.")
            return False

        sid = int(self._pending_photo_student_id)
        photo_bytes = self._captured_photo_jpeg

        def _retry():
            self._students_api.upload_face_photo(sid, photo_bytes)
            return {
                "embedding_saved": True,
                "student_id": sid,
                "photo_uploaded": True,
                "photo_error": None,
                "message": "Representative photograph uploaded successfully.",
            }

        return self._start_api_worker(
            _retry,
            self._on_registration_submitted,
            "Retrying photograph upload...",
        )

    def _on_registration_submitted(self, response: dict[str, Any]) -> None:
        self._submitting = False
        self._captured_sample_count = 0
        self._captured_embedding = None
        self._is_registered = True
        self.reg_status_label.setText("Face Status: Registered")
        self.progress_label.setText(f"Samples: 0 / {self.TARGET_SAMPLES}")
        if response.get("photo_uploaded"):
            self._captured_photo_jpeg = None
            self._pending_photo_student_id = None
        elif response.get("photo_error"):
            self._pending_photo_student_id = response.get("student_id")
        else:
            self._captured_photo_jpeg = None
            self._pending_photo_student_id = None
        msg = response.get("message") or "Face registered successfully."
        self.status_label.setText(msg)
        self._refresh_auth_and_controls()
