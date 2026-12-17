from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from services.device_coordinator import CoordinatorStatus, DeviceCoordinator
from services.local_db import LocalDatabase
from ui.workers import SyncWorker


class DeviceSyncStatusPage(QWidget):
    """Displays device sync status and triggers non-blocking SyncWorker actions."""

    sync_status_changed = Signal(object)

    def __init__(
        self,
        *,
        coordinator: Optional[DeviceCoordinator] = None,
        local_db: Optional[LocalDatabase] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._local_db = local_db
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._active_worker: Optional[SyncWorker] = None
        self._shutting_down: bool = False
        self._build_ui()
        self.refresh_from_local()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        title = QLabel("Device Sync & Status")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        layout.addWidget(title)

        form = QFormLayout()
        self.device_status_value = QLabel("Unknown")
        self.institute_value = QLabel("Not Configured")
        self.connection_value = QLabel("Not Connected")
        self.sync_state_value = QLabel("Idle")
        self.last_sync_value = QLabel("Never")
        self.last_embedding_sync_value = QLabel("Never")
        self.last_metadata_sync_value = QLabel("Never")
        self.last_attendance_upload_value = QLabel("Never")
        self.offline_auth_expires_value = QLabel("Unknown")
        self.cache_freshness_value = QLabel("Unknown")
        self.cursor_value = QLabel("0")
        self.pending_attendance_value = QLabel("0")
        self.cached_embeddings_value = QLabel("0")
        self.last_error_value = QLabel("None")
        self.last_error_value.setWordWrap(True)
        self.reconciliation_status_value = QLabel("Inactive")
        self.reconciliation_generation_value = QLabel("None")
        self.reconciliation_progress_value = QLabel("No")
        self.reconciliation_checked_value = QLabel("0")
        self.reconciliation_restored_value = QLabel("0")
        self.reconciliation_present_value = QLabel("0")
        self.reconciliation_review_value = QLabel("0")
        self.reconciliation_error_value = QLabel("None")
        self.reconciliation_error_value.setWordWrap(True)

        form.addRow("Device Status:", self.device_status_value)
        form.addRow("Institute Identity:", self.institute_value)
        form.addRow("Online / Auth Status:", self.connection_value)
        form.addRow("Sync State:", self.sync_state_value)
        form.addRow("Last Sync Time:", self.last_sync_value)
        form.addRow("Last Embedding Sync:", self.last_embedding_sync_value)
        form.addRow("Last Metadata Sync:", self.last_metadata_sync_value)
        form.addRow("Last Attendance Upload:", self.last_attendance_upload_value)
        form.addRow("Offline Auth Expiry:", self.offline_auth_expires_value)
        form.addRow("Cache Freshness:", self.cache_freshness_value)
        form.addRow("Embedding Cursor:", self.cursor_value)
        form.addRow("Cached Embeddings:", self.cached_embeddings_value)
        form.addRow("Pending Attendance:", self.pending_attendance_value)
        form.addRow("Last Sync Error:", self.last_error_value)
        form.addRow("Recovery / Reconciliation:", self.reconciliation_status_value)
        form.addRow("Recovery Generation:", self.reconciliation_generation_value)
        form.addRow("Reconciliation In Progress:", self.reconciliation_progress_value)
        form.addRow("Events Checked:", self.reconciliation_checked_value)
        form.addRow("Events Restored:", self.reconciliation_restored_value)
        form.addRow("Events Already Present:", self.reconciliation_present_value)
        form.addRow("Events Admin Review:", self.reconciliation_review_value)
        form.addRow("Last Reconciliation Error:", self.reconciliation_error_value)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        self.startup_sync_btn = QPushButton("Connect & Sync")
        self.incremental_sync_btn = QPushButton("Sync Embeddings")
        self.upload_attendance_btn = QPushButton("Upload Attendance")
        self.refresh_btn = QPushButton("Refresh")

        self.startup_sync_btn.clicked.connect(lambda: self.start_sync("startup"))
        self.incremental_sync_btn.clicked.connect(lambda: self.start_sync("sync_incremental"))
        self.upload_attendance_btn.clicked.connect(lambda: self.start_sync("upload_attendance"))
        self.refresh_btn.clicked.connect(self.refresh_from_local)

        btn_row.addWidget(self.startup_sync_btn)
        btn_row.addWidget(self.incremental_sync_btn)
        btn_row.addWidget(self.upload_attendance_btn)
        btn_row.addWidget(self.refresh_btn)
        layout.addLayout(btn_row)

        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        layout.addWidget(self.feedback_label)
        layout.addStretch()

    def refresh_from_local(self) -> None:
        cfg = self._local_db.load_device_config() if self._local_db is not None else None
        if cfg is not None:
            self.institute_value.setText(
                f"{cfg['institute_slug']} (ID: {cfg['institute_id']})"
            )
            self.device_status_value.setText(str(cfg["device_status"]))
            self.last_sync_value.setText(str(cfg["last_sync_at"] or "Never"))
        else:
            self.institute_value.setText("Not Configured")
            self.device_status_value.setText("Not Enrolled")
            self.last_sync_value.setText("Never")

        if self._coordinator is not None:
            status = self._coordinator.get_status()
            self.apply_coordinator_status(status)

    def apply_coordinator_status(self, status: CoordinatorStatus) -> None:
        self.device_status_value.setText(status.device_status or "Not Enrolled")
        self.last_sync_value.setText(status.last_sync_at or "Never")
        self.last_embedding_sync_value.setText(
            status.last_embedding_sync_at or status.last_sync_at or "Never"
        )
        self.last_metadata_sync_value.setText(
            status.last_metadata_sync_at or status.metadata_last_sync_at or "Never"
        )
        self.last_attendance_upload_value.setText(
            status.last_attendance_upload_at or "Never"
        )
        self.offline_auth_expires_value.setText(
            status.offline_auth_expires_at or "Not Authorized"
        )
        auth_lbl = "Fresh" if status.auth_fresh else "Expired/Missing"
        emb_lbl = "Fresh" if status.embedding_fresh else "Expired/Missing"
        if status.metadata_fresh:
            meta_lbl = "Fresh"
        elif status.metadata_degraded:
            meta_lbl = "Degraded"
        else:
            meta_lbl = "Expired/Missing"
        self.cache_freshness_value.setText(
            f"Auth: {auth_lbl} | Embeddings: {emb_lbl} | Metadata: {meta_lbl}"
        )
        self.cursor_value.setText(str(status.last_cursor))
        self.cached_embeddings_value.setText(str(status.cached_embeddings))
        self.pending_attendance_value.setText(str(status.pending_attendance))
        self.last_error_value.setText(status.last_error or "None")

        if status.reconciliation_completed and status.reconciliation_generation:
            rec_label = "Completed"
        elif status.reconciliation_active:
            rec_label = "Recovery Required (Active)"
        else:
            rec_label = "Inactive"
        self.reconciliation_status_value.setText(rec_label)
        self.reconciliation_generation_value.setText(
            status.reconciliation_generation or "None"
        )
        self.reconciliation_progress_value.setText(
            "Yes" if status.reconciliation_in_progress else "No"
        )
        self.reconciliation_checked_value.setText(str(status.reconciliation_events_checked))
        self.reconciliation_restored_value.setText(str(status.reconciliation_events_restored))
        self.reconciliation_present_value.setText(
            str(status.reconciliation_events_already_present)
        )
        self.reconciliation_review_value.setText(
            str(status.reconciliation_events_admin_review)
        )
        self.reconciliation_error_value.setText(status.reconciliation_last_error or "None")

        if self._active_worker is not None and self._active_worker.isRunning():
            self.sync_state_value.setText("Running")
        elif status.sync_state == "WAITING":
            self.sync_state_value.setText("Waiting (Identity Transition)")
        elif status.sync_state == "RUNNING":
            self.sync_state_value.setText("Running")
        elif status.sync_state == "BLOCKED":
            self.sync_state_value.setText(f"Blocked ({status.block_reason})")
        elif status.sync_state == "ERROR":
            self.sync_state_value.setText("Error")
        else:
            self.sync_state_value.setText("Idle")

        if status.block_reason:
            self.connection_value.setText(f"Blocked ({status.block_reason})")
        elif status.server_authorized:
            self.connection_value.setText("Online (Server Authorized)")
        elif status.offline_mode:
            self.connection_value.setText("Offline (Local Cache Ready)")
        else:
            self.connection_value.setText("Not Ready")

    def _set_buttons_enabled(self, enabled: bool) -> None:
        self.startup_sync_btn.setEnabled(enabled)
        self.incremental_sync_btn.setEnabled(enabled)
        self.upload_attendance_btn.setEnabled(enabled)

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        worker = self._active_worker
        if worker is not None:
            for sig, slot in (
                (worker.finished_ok, self._on_sync_ok),
                (worker.failed, self._on_sync_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

    def start_sync(self, operation: str) -> bool:
        if self._is_shutting_down():
            return False
        if self._coordinator is None:
            self.feedback_label.setText("Device coordinator is not configured.")
            return False
        if self._active_worker is not None and self._active_worker.isRunning():
            self.feedback_label.setText("A synchronization operation is already running.")
            return False

        self._set_buttons_enabled(False)
        self.sync_state_value.setText("Running")
        self.feedback_label.setText(f"Running {operation}...")

        worker = SyncWorker(self._coordinator, operation, parent=self)
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(self._on_sync_ok)
        worker.failed.connect(self._on_sync_failed)
        worker.start()
        return True

    def _on_sync_ok(self, operation: str, result: object) -> None:
        if self._is_shutting_down():
            return
        self._set_buttons_enabled(True)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        if self._coordinator is not None:
            status = self._coordinator.get_status()
            self.apply_coordinator_status(status)
            self.sync_status_changed.emit(status)
        self.feedback_label.setText(f"{operation} completed successfully.")

    def _on_sync_failed(self, operation: str, code: str, message: str) -> None:
        if self._is_shutting_down():
            return
        self._set_buttons_enabled(True)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        if self._coordinator is not None:
            status = self._coordinator.get_status()
            self.apply_coordinator_status(status)
            self.sync_status_changed.emit(status)
        self.feedback_label.setText(f"{operation} failed [{code}]: {message}")
