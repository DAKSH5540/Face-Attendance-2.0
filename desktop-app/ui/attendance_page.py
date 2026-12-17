from datetime import datetime
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from services.device_coordinator import (
    CoordinatorRecognitionResult,
    CoordinatorStatus,
    DeviceCoordinator,
)
from ui.workers import CameraRecognitionWorker

RECOGNITION_STATES = frozenset(
    {
        "CAMERA_STARTING",
        "CAMERA_READY",
        "NO_FACE",
        "MULTIPLE_FACES",
        "RECOGNIZING",
        "RECOGNIZED",
        "UNKNOWN_PERSON",
        "ALREADY_MARKED",
        "ATTENDANCE_QUEUED",
        "CAMERA_ERROR",
        "DEVICE_BLOCKED",
        "OFFLINE",
    }
)


class AttendancePage(QWidget):
    """Live attendance kiosk page connected to DeviceCoordinator and CameraRecognitionWorker."""

    def __init__(
        self,
        *,
        coordinator: Optional[DeviceCoordinator] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        recognition_interval_sec: float = 0.30,
        stop_wait_ms: int = 3000,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._recognition_interval_sec = recognition_interval_sec
        self._stop_wait_ms = stop_wait_ms
        self._worker: Optional[CameraRecognitionWorker] = None
        self.current_state: str = "CAMERA_READY"
        self._last_recognized_student_id: Optional[int] = None
        self._shutting_down: bool = False

        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._update_datetime)

        self._build_ui()
        self._update_datetime()
        self.refresh_status()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(16)

        # ── Header Row ─────────────────────────────────────────────────────────
        header = QHBoxLayout()
        title = QLabel("Live Attendance")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        header.addWidget(title)
        header.addStretch()

        self.datetime_label = QLabel("")
        self.datetime_label.setStyleSheet("font-size: 14px; color: #475569;")
        header.addWidget(self.datetime_label)
        root.addLayout(header)

        # ── Status Bar ─────────────────────────────────────────────────────────
        status_bar = QHBoxLayout()
        self.device_status_label = QLabel("Device: Not Ready")
        self.connection_status_label = QLabel("Connection: Unknown")
        self.pending_count_label = QLabel("Pending Sync: 0")
        status_bar.addWidget(self.device_status_label)
        status_bar.addWidget(self.connection_status_label)
        status_bar.addWidget(self.pending_count_label)
        status_bar.addStretch()
        root.addLayout(status_bar)

        # ── Main Content (Preview + Recognition Panel) ─────────────────────────
        body = QHBoxLayout()
        body.setSpacing(20)

        # Left: Camera Preview
        preview_frame = QFrame()
        preview_frame.setFrameShape(QFrame.StyledPanel)
        preview_layout = QVBoxLayout(preview_frame)

        self.preview_label = QLabel("Camera Inactive")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setMinimumSize(480, 360)
        self.preview_label.setStyleSheet(
            "background-color: #0f172a; color: #cbd5e1; border-radius: 8px;"
        )
        preview_layout.addWidget(self.preview_label)

        self.camera_status_label = QLabel("Camera: Idle")
        preview_layout.addWidget(self.camera_status_label)
        body.addWidget(preview_frame, stretch=3)

        # Right: Recognition & Attendance Panel
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setAlignment(Qt.AlignTop)
        panel_layout.setSpacing(12)

        self.detection_status_label = QLabel("Status: Idle")
        self.detection_status_label.setStyleSheet("font-size: 16px; font-weight: bold;")
        panel_layout.addWidget(self.detection_status_label)

        self.student_label = QLabel("Student: —")
        self.student_label.setStyleSheet("font-size: 18px; font-weight: bold;")
        panel_layout.addWidget(self.student_label)

        self.roll_number_label = QLabel("Roll No: —")
        self.roll_number_label.setStyleSheet("font-size: 14px;")
        panel_layout.addWidget(self.roll_number_label)

        self.class_section_label = QLabel("")
        self.class_section_label.setStyleSheet("font-size: 14px; color: #475569;")
        self.class_section_label.setWordWrap(True)
        panel_layout.addWidget(self.class_section_label)

        self.attendance_result_label = QLabel("Waiting for face...")
        self.attendance_result_label.setWordWrap(True)
        panel_layout.addWidget(self.attendance_result_label)

        btn_row = QHBoxLayout()
        self.start_btn = QPushButton("Start Camera")
        self.stop_btn = QPushButton("Stop Camera")
        self.start_btn.clicked.connect(self.start_recognition)
        self.stop_btn.clicked.connect(self.stop_recognition)
        btn_row.addWidget(self.start_btn)
        btn_row.addWidget(self.stop_btn)
        panel_layout.addLayout(btn_row)
        panel_layout.addStretch()

        body.addWidget(panel, stretch=2)
        root.addLayout(body)

    def _update_datetime(self) -> None:
        self.datetime_label.setText(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def _set_state(self, state: str, detail: str = "") -> None:
        if state not in RECOGNITION_STATES:
            raise ValueError(f"Unsupported recognition state: {state!r}")
        self.current_state = state
        self.detection_status_label.setText(f"Status: {state}")
        if detail:
            self.attendance_result_label.setText(detail)

    def refresh_status(self) -> Optional[CoordinatorStatus]:
        if self._coordinator is None:
            self.device_status_label.setText("Device: Not Configured")
            self.connection_status_label.setText("Connection: Offline")
            self.pending_count_label.setText("Pending Sync: 0")
            return None

        status = self._coordinator.get_status()
        self.device_status_label.setText(
            f"Device: {status.device_status or 'Not Enrolled'}"
        )
        self.pending_count_label.setText(f"Pending Sync: {status.pending_attendance}")

        if status.block_reason:
            self.connection_status_label.setText(f"Blocked ({status.block_reason})")
            self._set_state("DEVICE_BLOCKED", f"Recognition blocked: {status.block_reason}")
        elif status.metadata_degraded and status.ready:
            self.connection_status_label.setText("Degraded (Metadata Sync Pending)")
        elif status.server_authorized:
            self.connection_status_label.setText("Online (Server Authorized)")
        elif status.offline_mode:
            self.connection_status_label.setText("Offline (Local Cache Ready)")
            if self._worker is None or not self._worker.isRunning():
                self._set_state("OFFLINE", "Operating offline with local cache.")
        else:
            self.connection_status_label.setText("Not Ready")
        return status

    def _apply_student_display(
        self,
        *,
        student_id: int,
        student_name: Optional[str],
        roll_number: Optional[str],
        class_name: Optional[str],
        section_name: Optional[str],
        metadata_available: bool,
    ) -> None:
        if metadata_available and student_name:
            self.student_label.setText(student_name)
            self.roll_number_label.setText(f"Roll No: {roll_number}")
            self.class_section_label.setText(f"{class_name} - Section {section_name}")
        else:
            self.student_label.setText(f"Student #{student_id}")
            self.roll_number_label.setText("Roll No: —")
            self.class_section_label.setText("Student details are not synchronized yet")

    def refresh_displayed_metadata(self, _status: object = None) -> None:
        """Refresh displayed student metadata safely without restarting the camera."""
        if self._last_recognized_student_id is None or self._coordinator is None:
            return
        meta = self._coordinator.lookup_student_metadata(self._last_recognized_student_id)
        self._apply_student_display(
            student_id=self._last_recognized_student_id,
            student_name=meta["student_name"],
            roll_number=meta["roll_number"],
            class_name=meta["class_name"],
            section_name=meta["section_name"],
            metadata_available=meta["metadata_available"],
        )

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def _disconnect_worker_signals(self, worker: CameraRecognitionWorker) -> None:
        for sig, slot in (
            (worker.frame_ready, self._on_frame_ready),
            (worker.state_changed, self._on_worker_state),
            (worker.recognition_result, self._on_recognition_result),
            (worker.camera_error, self._on_camera_error),
            (worker.security_blocked, self._on_security_blocked),
        ):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        if self._clock_timer.isActive():
            self._clock_timer.stop()
        if self._worker is not None:
            self._disconnect_worker_signals(self._worker)

    def on_page_entered(self) -> bool:
        """Start clock and camera worker only if coordinator is ready and not shutting down."""
        if self._is_shutting_down():
            return False
        if not self._clock_timer.isActive():
            self._clock_timer.start()
        status = self.refresh_status()
        if status is None or not status.ready or status.block_reason is not None:
            return False
        return self.start_recognition()

    def start_recognition(self) -> bool:
        if self._is_shutting_down():
            return False
        if self._coordinator is None:
            self._set_state("DEVICE_BLOCKED", "Device coordinator is not configured.")
            return False
        if self._worker is not None and self._worker.isRunning():
            return False

        status = self.refresh_status()
        if status is None or not status.ready or status.block_reason is not None:
            if status and not status.block_reason:
                self._set_state(
                    "DEVICE_BLOCKED",
                    "Device is not ready. Connect and sync on Device Sync & Status first.",
                )
            return False

        self._set_state("CAMERA_STARTING", "Starting camera...")
        self.camera_status_label.setText("Camera: Starting...")

        worker = CameraRecognitionWorker(
            self._coordinator,
            recognition_interval_sec=self._recognition_interval_sec,
            parent=self,
        )
        self._worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.frame_ready.connect(self._on_frame_ready)
        worker.state_changed.connect(self._on_worker_state)
        worker.recognition_result.connect(self._on_recognition_result)
        worker.camera_error.connect(self._on_camera_error)
        worker.security_blocked.connect(self._on_security_blocked)
        worker.finished.connect(self._on_worker_finished)
        worker.start()
        return True

    def stop_recognition(self) -> bool:
        """Request worker stop and return True only if the worker has terminated."""
        if self._clock_timer.isActive():
            self._clock_timer.stop()
        worker = self._worker
        if worker is not None:
            self._disconnect_worker_signals(worker)
            if worker.isRunning():
                worker.stop()
                worker.quit()
                stopped = worker.wait(self._stop_wait_ms)
                if not stopped or worker.isRunning():
                    # Do NOT clear self._worker or touch camera while worker thread is still running
                    return False
            self._worker = None
        if self._coordinator is not None:
            self._coordinator._camera_service.release()
        self.camera_status_label.setText("Camera: Stopped")
        self.preview_label.setPixmap(QPixmap())
        self.preview_label.setText("Camera Inactive")
        return True

    def _on_frame_ready(self, image: QImage) -> None:
        if self._is_shutting_down() or image.isNull():
            return
        pixmap = QPixmap.fromImage(image)
        scaled = pixmap.scaled(
            self.preview_label.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.preview_label.setPixmap(scaled)

    def _on_worker_state(self, state: str) -> None:
        if self._is_shutting_down():
            return
        if state == "CAMERA_READY":
            self.camera_status_label.setText("Camera: Ready")
        elif state == "CAMERA_STARTING":
            self.camera_status_label.setText("Camera: Starting...")
        if state in RECOGNITION_STATES:
            self._set_state(state)

    def _on_recognition_result(self, result: CoordinatorRecognitionResult) -> None:
        if self._is_shutting_down():
            return
        if result.capture_status == "NO_FACE":
            self._last_recognized_student_id = None
            self.student_label.setText("Student: —")
            self.roll_number_label.setText("Roll No: —")
            self.class_section_label.setText("")
            self._set_state("NO_FACE", "No face detected. Please face the camera.")
            return

        if result.capture_status == "MULTIPLE_FACES":
            self._last_recognized_student_id = None
            self.student_label.setText("Student: —")
            self.roll_number_label.setText("Roll No: —")
            self.class_section_label.setText("")
            self._set_state("MULTIPLE_FACES", "Multiple faces detected. One person at a time.")
            return

        if not result.recognized or result.student_id is None:
            self._last_recognized_student_id = None
            self.student_label.setText("Student: Unknown")
            self.roll_number_label.setText("Roll No: —")
            self.class_section_label.setText("")
            self._set_state("UNKNOWN_PERSON", "Unknown Person")
            return

        self._last_recognized_student_id = result.student_id
        self._apply_student_display(
            student_id=result.student_id,
            student_name=result.student_name,
            roll_number=result.roll_number,
            class_name=result.class_name,
            section_name=result.section_name,
            metadata_available=result.metadata_available,
        )
        display_name = result.student_name if (result.metadata_available and result.student_name) else f"Student #{result.student_id}"
        if result.enqueued:
            self._set_state(
                "ATTENDANCE_QUEUED",
                f"{display_name}: Attendance queued locally (pending sync).",
            )
            self.refresh_status()
        elif result.cooldown_active:
            self._set_state(
                "ALREADY_MARKED",
                f"{display_name}: Recently marked (cooldown active).",
            )
        else:
            self._set_state("RECOGNIZED", f"Recognized {display_name}.")

    def _on_camera_error(self, message: str) -> None:
        if self._is_shutting_down():
            return
        self.camera_status_label.setText("Camera: Error")
        self._set_state("CAMERA_ERROR", f"Camera error: {message}")

    def _on_security_blocked(self, reason: str, detail: str) -> None:
        if self._is_shutting_down():
            return
        self.camera_status_label.setText("Camera: Blocked")
        self._set_state("DEVICE_BLOCKED", f"Blocked [{reason}]: {detail}")
        self.refresh_status()

    def _on_worker_finished(self) -> None:
        if self._worker is not None and not self._worker.isRunning():
            self._worker = None
