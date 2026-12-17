from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from api.attendance_api import AttendanceAPI
from api.students_api import HumanAuthRequiredError
from controllers.dashboard_controller import DashboardController
from controllers.login_controller import LoginController
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from services.device_coordinator import CoordinatorStatus, DeviceCoordinator
from ui.login_window import LoginWindow
from ui.workers import HumanApiWorker


class DashboardPage(QWidget):
    """Institute dashboard showing attendance KPIs, class summary, and device/sync status."""

    def __init__(
        self,
        auto_load: bool = True,
        *,
        coordinator: Optional[DeviceCoordinator] = None,
        attendance_api: Optional[AttendanceAPI] = None,
        login_controller: Optional[LoginController] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._attendance_api = attendance_api
        self._login_controller = login_controller
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._active_worker: Optional[HumanApiWorker] = None
        self._shutting_down = False
        self.build_ui()
        self.refresh_device_status()
        if auto_load:
            self.load_dashboard()

    def _make_card(self, label_text: str, initial_value: str) -> tuple[QFrame, QLabel]:
        card = QFrame()
        card.setFrameShape(QFrame.StyledPanel)
        card.setStyleSheet(
            "QFrame { border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px; background: #f8fafc; }"
        )
        vbox = QVBoxLayout(card)
        lbl = QLabel(label_text)
        lbl.setStyleSheet("font-size: 12px; color: #475569; border: none;")
        val = QLabel(initial_value)
        val.setStyleSheet("font-size: 20px; font-weight: bold; color: #0f172a; border: none;")
        val.setWordWrap(True)
        vbox.addWidget(lbl)
        vbox.addWidget(val)
        return card, val

    def build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        header = QHBoxLayout()
        title = QLabel("Dashboard")
        title.setStyleSheet("font-size: 24px; font-weight: bold;")
        header.addWidget(title)
        header.addStretch()

        self.sign_in_btn = QPushButton("Admin Sign In")
        self.sign_in_btn.clicked.connect(self._prompt_login)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.load_dashboard)
        header.addWidget(self.sign_in_btn)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)

        grid = QGridLayout()
        grid.setSpacing(12)

        c1, self.students_value = self._make_card("Total Students", "0")
        c2, self.attendance_value = self._make_card("Marked Today", "0")
        c3, self.present_absent_value = self._make_card("Present / Absent", "0 / 0")
        c4, self.connectivity_value = self._make_card("Device Connectivity", "Unknown")
        c5, self.sync_value = self._make_card("Synchronization Status", "Idle")

        grid.addWidget(c1, 0, 0)
        grid.addWidget(c2, 0, 1)
        grid.addWidget(c3, 0, 2)
        grid.addWidget(c4, 1, 0)
        grid.addWidget(c5, 1, 1, 1, 2)
        layout.addLayout(grid)

        # Preserve legacy label attributes for any existing callers
        self.students_label = self.students_value
        self.attendance_label = self.attendance_value
        self.faces_label = QLabel("Registered Faces: 0")
        self.unknown_label = QLabel("Unknown Faces: 0")

        self.status_label = QLabel("Ready")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        summary_title = QLabel("Today's Class-wise Attendance Summary")
        summary_title.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(summary_title)

        self.class_table = QTableWidget(0, 2)
        self.class_table.setHorizontalHeaderLabels(["Class", "Marked Present Today"])
        self.class_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.class_table.setEditTriggers(QTableWidget.NoEditTriggers)
        layout.addWidget(self.class_table)

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def begin_shutdown(self) -> None:
        self._shutting_down = True

    def _prompt_login(self) -> None:
        if self._login_controller is None:
            QMessageBox.information(
                self, "Sign In Unavailable", "Login controller is not configured."
            )
            return
        dlg = LoginWindow(self._login_controller, parent=self)
        if dlg.exec():
            self.load_dashboard()

    def refresh_device_status(self, status: Optional[CoordinatorStatus] = None) -> None:
        if status is None and self._coordinator is not None:
            status = self._coordinator.get_status()
        if status is None:
            self.connectivity_value.setText("Not Configured")
            self.sync_value.setText("Unavailable")
            return

        if status.block_reason:
            self.connectivity_value.setText(f"Blocked ({status.block_reason})")
        elif status.server_authorized:
            self.connectivity_value.setText("Online (Authorized)")
        elif status.offline_mode:
            self.connectivity_value.setText("Offline (Local Ready)")
        else:
            self.connectivity_value.setText("Not Ready")

        self.sync_value.setText(
            f"{status.sync_state} | Pending: {status.pending_attendance} | Synced: {status.synced_attendance}"
        )

    def load_dashboard(self) -> None:
        self.refresh_device_status()
        if self._is_shutting_down():
            return

        if self._attendance_api is None:
            # Backward-compatible fallback for standalone DashboardPage()
            success, data = DashboardController.load_dashboard()
            if not success:
                self.status_label.setText("Sign in as Admin to view server statistics.")
                return
            self.students_value.setText(str(data.get("students", 0)))
            self.attendance_value.setText(str(data.get("today_attendance", 0)))
            self.faces_label.setText(f"Registered Faces: {data.get('registered_faces', 0)}")
            self.unknown_label.setText(f"Unknown Faces: {data.get('unknown_faces', 0)}")
            return

        if self._active_worker is not None and self._active_worker.isRunning():
            return

        self.status_label.setText("Loading dashboard statistics...")
        self.refresh_btn.setEnabled(False)
        today_str = datetime.now(timezone.utc).date().isoformat()

        def _fetch():
            summary = self._attendance_api.get_daily_summary()
            att_list = self._attendance_api.list_attendance(
                attendance_date=summary.get("attendance_date") or today_str,
                page=1,
                limit=100,
            )
            return summary, att_list

        worker = HumanApiWorker(_fetch)
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(self._on_loaded)
        worker.failed.connect(self._on_load_failed)
        worker.start()

    def _on_loaded(self, payload: tuple[dict[str, Any], dict[str, Any]]) -> None:
        self.refresh_btn.setEnabled(True)
        summary, att_list = payload
        total = int(summary.get("total_active_students", 0))
        present = int(summary.get("present_count", 0))
        absent = int(summary.get("absent_count", 0))
        rate = summary.get("attendance_rate", 0.0)

        self.students_value.setText(str(total))
        self.attendance_value.setText(f"{present} ({rate:.1f}%)")
        self.present_absent_value.setText(f"{present} / {absent}")

        class_counts: Counter[str] = Counter()
        for item in att_list.get("items") or []:
            cls_name = str(item.get("class_name") or "Unassigned")
            class_counts[cls_name] += 1

        self.class_table.setRowCount(len(class_counts))
        for idx, (cls_name, count) in enumerate(sorted(class_counts.items())):
            self.class_table.setItem(idx, 0, QTableWidgetItem(cls_name))
            self.class_table.setItem(idx, 1, QTableWidgetItem(str(count)))

        self.status_label.setText(
            f"Updated for {summary.get('attendance_date', 'today')} ({summary.get('timezone', 'UTC')})."
        )

    def _on_load_failed(self, exc: Exception) -> None:
        self.refresh_btn.setEnabled(True)
        if isinstance(exc, HumanAuthRequiredError):
            self.status_label.setText("Sign in as Admin to load institute dashboard statistics.")
        else:
            self.status_label.setText(f"Failed to load dashboard statistics: {exc}")
