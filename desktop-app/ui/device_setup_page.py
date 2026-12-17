from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from services.device_enrollment_service import DeviceEnrollmentService
from services.local_db import LocalDatabase
from ui.workers import EnrollWorker


class DeviceSetupPage(QWidget):
    """Device enrollment and post-approval secret provisioning page."""

    device_enrolled = Signal(dict)
    secret_provisioned = Signal()

    def __init__(
        self,
        *,
        enrollment_service: Optional[DeviceEnrollmentService] = None,
        local_db: Optional[LocalDatabase] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._enrollment_service = enrollment_service
        self._local_db = local_db
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._active_worker: Optional[EnrollWorker] = None
        self._shutting_down: bool = False
        self._build_ui()
        self.refresh_device_status()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        title = QLabel("Device Setup")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        layout.addWidget(title)

        self.device_status_label = QLabel("Device Status: Not Enrolled")
        layout.addWidget(self.device_status_label)

        # ── Enrollment Form ────────────────────────────────────────────────────
        enroll_group = QGroupBox("1. Enroll Device (Pending Admin Approval)")
        enroll_form = QFormLayout(enroll_group)

        self.institute_slug_input = QLineEdit()
        self.institute_slug_input.setPlaceholderText("e.g. lovely-professional-university")
        enroll_form.addRow("Institute Slug:", self.institute_slug_input)

        self.device_identifier_input = QLineEdit()
        self.device_identifier_input.setPlaceholderText("e.g. main-gate-kiosk-01")
        enroll_form.addRow("Device Identifier:", self.device_identifier_input)

        self.device_name_input = QLineEdit()
        self.device_name_input.setPlaceholderText("e.g. Main Gate Camera")
        enroll_form.addRow("Device Name:", self.device_name_input)

        self.enrollment_code_input = QLineEdit()
        self.enrollment_code_input.setEchoMode(QLineEdit.Password)
        self.enrollment_code_input.setPlaceholderText("One-time enrollment code")
        enroll_form.addRow("Enrollment Code:", self.enrollment_code_input)

        self.enroll_button = QPushButton("Enroll Device")
        self.enroll_button.clicked.connect(self.submit_enrollment)
        enroll_form.addRow("", self.enroll_button)

        self.enroll_feedback_label = QLabel("")
        self.enroll_feedback_label.setWordWrap(True)
        enroll_form.addRow("", self.enroll_feedback_label)

        layout.addWidget(enroll_group)

        # ── Secret Provisioning Form ───────────────────────────────────────────
        secret_group = QGroupBox("2. Provision Approved Device Secret")
        secret_layout = QVBoxLayout(secret_group)

        note = QLabel(
            "After an Institute Admin approves this PENDING device in the admin portal, "
            "paste the one-time device secret below to store it in the OS credential store."
        )
        note.setWordWrap(True)
        secret_layout.addWidget(note)

        secret_form = QFormLayout()
        self.device_secret_input = QLineEdit()
        self.device_secret_input.setEchoMode(QLineEdit.Password)
        self.device_secret_input.setPlaceholderText("One-time device secret from admin approval")
        secret_form.addRow("Device Secret:", self.device_secret_input)

        self.provision_secret_button = QPushButton("Save Device Secret")
        self.provision_secret_button.clicked.connect(self.submit_provisioned_secret)
        secret_form.addRow("", self.provision_secret_button)

        self.secret_feedback_label = QLabel("")
        self.secret_feedback_label.setWordWrap(True)
        secret_form.addRow("", self.secret_feedback_label)

        secret_layout.addLayout(secret_form)
        layout.addWidget(secret_group)
        layout.addStretch()

    def validate_enroll_inputs(self) -> tuple[bool, str]:
        if not self.institute_slug_input.text().strip():
            return False, "Institute slug is required."
        if not self.device_identifier_input.text().strip():
            return False, "Device identifier is required."
        if not self.device_name_input.text().strip():
            return False, "Device name is required."
        if not self.enrollment_code_input.text().strip():
            return False, "Enrollment code is required."
        return True, ""

    def refresh_device_status(self) -> None:
        if self._local_db is None:
            return
        cfg = self._local_db.load_device_config()
        if cfg is None:
            self.device_status_label.setText("Device Status: Not Enrolled")
            return
        self.device_status_label.setText(
            f"Device Status: {cfg['device_status']} "
            f"(Institute: {cfg['institute_slug']}, Device: {cfg['device_identifier']})"
        )

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        worker = self._active_worker
        if worker is not None:
            for sig, slot in (
                (worker.enrolled_ok, self._on_enrolled_ok),
                (worker.enroll_failed, self._on_enroll_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

    def submit_enrollment(self) -> None:
        if self._is_shutting_down():
            return
        if self._enrollment_service is None:
            self.enroll_feedback_label.setText("Enrollment service is not configured.")
            return
        if self._active_worker is not None and self._active_worker.isRunning():
            self.enroll_feedback_label.setText("Enrollment already in progress.")
            return

        valid, err = self.validate_enroll_inputs()
        if not valid:
            self.enroll_feedback_label.setText(err)
            return

        slug = self.institute_slug_input.text().strip()
        identifier = self.device_identifier_input.text().strip()
        name = self.device_name_input.text().strip()
        code = self.enrollment_code_input.text().strip()
        self.enrollment_code_input.clear()

        self.enroll_button.setEnabled(False)
        self.enroll_feedback_label.setText("Enrolling device...")

        worker = EnrollWorker(
            self._enrollment_service,
            institute_slug=slug,
            enrollment_code=code,
            device_identifier=identifier,
            device_name=name,
            parent=self,
        )
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.enrolled_ok.connect(self._on_enrolled_ok)
        worker.enroll_failed.connect(self._on_enroll_failed)
        worker.start()

    def _on_enrolled_ok(self, result: dict) -> None:
        if self._is_shutting_down():
            return
        self.enroll_button.setEnabled(True)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        self.refresh_device_status()
        self.enroll_feedback_label.setText(
            f"Enrolled with status {result.get('device_status', 'PENDING')}. "
            "Await Institute Admin approval and provision the device secret."
        )
        self.device_enrolled.emit(result)

    def _on_enroll_failed(self, message: str) -> None:
        if self._is_shutting_down():
            return
        self.enroll_button.setEnabled(True)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        self.enroll_feedback_label.setText(f"Enrollment failed: {message}")

    def submit_provisioned_secret(self) -> None:
        if self._enrollment_service is None or self._local_db is None:
            self.secret_feedback_label.setText("Enrollment service is not configured.")
            return
        cfg = self._local_db.load_device_config()
        if cfg is None:
            self.secret_feedback_label.setText("Enroll the device before provisioning a secret.")
            return
        secret = self.device_secret_input.text().strip()
        if not secret:
            self.secret_feedback_label.setText("Device secret is required.")
            return
        self.device_secret_input.clear()
        try:
            self._enrollment_service.store_provisioned_secret(
                institute_slug=cfg["institute_slug"],
                device_identifier=cfg["device_identifier"],
                device_secret=secret,
            )
            self.secret_feedback_label.setText(
                "Device secret stored securely in the OS credential store."
            )
            self.secret_provisioned.emit()
        except Exception as exc:
            self.secret_feedback_label.setText(f"Failed to store secret: {exc}")
