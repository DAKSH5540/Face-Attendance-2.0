from pathlib import Path
from typing import Optional

from config import BASE_URL, save_server_url, validate_server_url
from core.session import Session
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from services.device_coordinator import DeviceCoordinator
from services.local_db import LocalDatabase


class SettingsPage(QWidget):
    """Device, institute, API server, and safe session/disconnect settings."""

    device_disconnected = Signal()
    admin_signed_out = Signal()

    def __init__(
        self,
        *,
        coordinator: Optional[DeviceCoordinator] = None,
        local_db: Optional[LocalDatabase] = None,
        api_base_url: str = BASE_URL,
        server_config_path: Optional[Path] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._local_db = local_db
        self._api_base_url = api_base_url
        self._server_config_path = server_config_path
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        title = QLabel("Device & Application Settings")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        layout.addWidget(title)

        identity_group = QGroupBox("Device & Institute Identity")
        id_form = QFormLayout(identity_group)
        self.device_name_value = QLabel("Not Configured")
        self.device_identifier_value = QLabel("Not Configured")
        self.device_id_value = QLabel("-")
        self.institute_value = QLabel("Not Configured")
        self.timezone_value = QLabel("-")
        self.model_version_value = QLabel("-")
        id_form.addRow("Device Name:", self.device_name_value)
        id_form.addRow("Device Identifier:", self.device_identifier_value)
        id_form.addRow("Device ID:", self.device_id_value)
        id_form.addRow("Institute:", self.institute_value)
        id_form.addRow("Timezone:", self.timezone_value)
        id_form.addRow("Embedding Model:", self.model_version_value)
        layout.addWidget(identity_group)

        conn_group = QGroupBox("Connection, Sync & Server Configuration")
        conn_form = QFormLayout(conn_group)
        self.connection_status_value = QLabel("Unknown")
        self.sync_status_value = QLabel("Idle")
        self.pending_queue_value = QLabel("0")
        self.api_server_value = QLabel(self._api_base_url)
        self.admin_session_value = QLabel("Not Signed In")
        conn_form.addRow("Connection Status:", self.connection_status_value)
        conn_form.addRow("Sync Status:", self.sync_status_value)
        conn_form.addRow("Offline Pending Queue:", self.pending_queue_value)
        conn_form.addRow("API Server URL:", self.api_server_value)

        server_edit_row = QHBoxLayout()
        self.server_url_input = QLineEdit(self._api_base_url)
        self.server_url_input.setPlaceholderText("https://attendance.example.com/api/v1")
        self.save_server_btn = QPushButton("Save Server URL")
        self.save_server_btn.clicked.connect(self.save_server_url_setting)
        server_edit_row.addWidget(self.server_url_input)
        server_edit_row.addWidget(self.save_server_btn)
        conn_form.addRow("Update Server URL:", server_edit_row)

        conn_form.addRow("Admin Session:", self.admin_session_value)
        layout.addWidget(conn_group)

        btn_row = QHBoxLayout()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        self.sign_out_btn = QPushButton("Sign Out Admin")
        self.sign_out_btn.clicked.connect(self.sign_out_admin)
        self.disconnect_btn = QPushButton("Disconnect Device (Preserve Offline Queue)")
        self.disconnect_btn.clicked.connect(self.disconnect_device)
        btn_row.addWidget(self.refresh_btn)
        btn_row.addWidget(self.sign_out_btn)
        btn_row.addWidget(self.disconnect_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        layout.addWidget(self.feedback_label)
        layout.addStretch()

    def refresh(self) -> None:
        cfg = self._local_db.load_device_config() if self._local_db is not None else None
        if cfg is not None:
            self.device_name_value.setText(str(cfg.get("device_name") or "-"))
            self.device_identifier_value.setText(str(cfg.get("device_identifier") or "-"))
            self.device_id_value.setText(str(cfg.get("device_id") or "-"))
            self.institute_value.setText(
                f"{cfg.get('institute_slug')} (ID: {cfg.get('institute_id')})"
            )
            self.timezone_value.setText(str(cfg.get("timezone") or "-"))
            self.model_version_value.setText(str(cfg.get("model_version") or "-"))
        else:
            self.device_name_value.setText("Not Enrolled")
            self.device_identifier_value.setText("Not Enrolled")
            self.device_id_value.setText("-")
            self.institute_value.setText("Not Configured")
            self.timezone_value.setText("-")
            self.model_version_value.setText("-")

        if self._coordinator is not None:
            st = self._coordinator.get_status()
            if st.block_reason:
                self.connection_status_value.setText(f"Blocked ({st.block_reason})")
            elif st.server_authorized:
                self.connection_status_value.setText("Online (Server Authorized)")
            elif st.offline_mode:
                self.connection_status_value.setText("Offline (Local Cache Ready)")
            else:
                self.connection_status_value.setText("Not Connected")
            self.sync_status_value.setText(
                f"{st.sync_state} (Last sync: {st.last_sync_at or 'Never'})"
            )
            self.pending_queue_value.setText(str(st.pending_attendance))
        else:
            self.connection_status_value.setText("Unavailable")
            self.sync_status_value.setText("Unavailable")
            self.pending_queue_value.setText("0")

        if Session.token:
            user_email = Session.user.get("email") if isinstance(Session.user, dict) else None
            self.admin_session_value.setText(
                f"Signed in ({user_email})" if user_email else "Signed in"
            )
            self.sign_out_btn.setEnabled(True)
        else:
            self.admin_session_value.setText("Not Signed In")
            self.sign_out_btn.setEnabled(False)

    def sign_out_admin(self, *, confirm: bool = True) -> bool:
        if not Session.token:
            self.feedback_label.setText("No active admin session.")
            return False
        if confirm:
            ans = QMessageBox.question(
                self,
                "Confirm Sign Out",
                "Sign out the current administrator session? Offline device attendance will continue working.",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return False
        Session.clear()
        self.refresh()
        self.feedback_label.setText("Administrator session cleared.")
        self.admin_signed_out.emit()
        return True

    def disconnect_device(self, *, confirm: bool = True) -> bool:
        if confirm:
            ans = QMessageBox.question(
                self,
                "Confirm Device Disconnect",
                "Clear the active device session token? All offline attendance records in the local queue will be preserved.",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return False

        if self._coordinator is not None:
            auth_svc = getattr(self._coordinator, "_auth_service", None)
            if auth_svc is not None:
                auth_svc.clear_token()
        Session.clear()
        self.refresh()
        self.feedback_label.setText(
            "Device session disconnected safely. Offline attendance queue records were preserved."
        )
        self.device_disconnected.emit()
        return True

    def save_server_url_setting(self) -> bool:
        if not Session.token:
            self.feedback_label.setText(
                "Admin sign-in is required to update the server URL."
            )
            return False

        raw_url = self.server_url_input.text()
        try:
            normalized = validate_server_url(raw_url)
            saved = save_server_url(
                normalized, config_path=self._server_config_path
            )
        except ValueError as exc:
            self.feedback_label.setText(f"Invalid server URL: {exc}")
            return False
        except OSError as exc:
            self.feedback_label.setText(f"Failed to save server configuration: {exc}")
            return False

        self._api_base_url = saved
        self.api_server_value.setText(saved)
        self.server_url_input.setText(saved)
        self.feedback_label.setText(
            "Server URL saved. Restart the application for all services to use the new server URL."
        )
        return True
