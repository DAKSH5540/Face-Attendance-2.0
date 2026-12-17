import logging
from typing import Optional

from api.attendance_api import AttendanceAPI
from api.students_api import StudentsAPI
from config import PERIODIC_SYNC_INTERVAL_MS
from controllers.login_controller import LoginController
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from services.camera_service import CameraService
from services.device_coordinator import DeviceCoordinator
from services.device_enrollment_service import DeviceEnrollmentService
from services.local_db import LocalDatabase
from ui.attendance_history_page import AttendanceHistoryPage
from ui.attendance_page import AttendancePage
from ui.dashboard_page import DashboardPage
from ui.device_setup_page import DeviceSetupPage
from ui.registration_page import FaceRegistrationPage
from ui.settings_page import SettingsPage
from ui.students_page import StudentsPage
from ui.sync_status_page import DeviceSyncStatusPage

logger = logging.getLogger(__name__)


def _create_placeholder_page(title: str, description: str) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setAlignment(Qt.AlignTop)
    layout.setContentsMargins(24, 24, 24, 24)
    layout.setSpacing(12)

    header = QLabel(title)
    header.setStyleSheet("font-size: 22px; font-weight: bold;")
    layout.addWidget(header)

    body = QLabel(description)
    body.setWordWrap(True)
    layout.addWidget(body)
    layout.addStretch()
    return page


class MainWindow(QMainWindow):
    """Top-level desktop window with sidebar navigation and safe resource lifecycle."""

    NAV_ITEMS = [
        ("Dashboard", "dashboard"),
        ("Live Attendance", "attendance"),
        ("Students", "students"),
        ("Face Registration", "registration"),
        ("Attendance History", "history"),
        ("Device Sync & Status", "sync_status"),
        ("Device Setup", "device_setup"),
        ("Settings", "settings"),
    ]

    def __init__(
        self,
        *,
        coordinator: Optional[DeviceCoordinator] = None,
        enrollment_service: Optional[DeviceEnrollmentService] = None,
        local_db: Optional[LocalDatabase] = None,
        camera_service: Optional[CameraService] = None,
        students_api: Optional[StudentsAPI] = None,
        attendance_api: Optional[AttendanceAPI] = None,
        login_controller: Optional[LoginController] = None,
        shutdown_wait_ms: int = 3000,
        periodic_sync_interval_ms: int = PERIODIC_SYNC_INTERVAL_MS,
        enable_periodic_sync: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._enrollment_service = enrollment_service
        self._local_db = local_db
        self._camera_service = camera_service or (
            coordinator.camera_service if coordinator is not None else None
        )
        self._students_api = students_api
        self._attendance_api = attendance_api or AttendanceAPI()
        self._login_controller = login_controller
        self._shutdown_wait_ms = max(50, int(shutdown_wait_ms))
        self._periodic_sync_interval_ms = max(100, int(periodic_sync_interval_ms))
        self._enable_periodic_sync = bool(enable_periodic_sync)
        self._active_workers: list[QThread] = []
        self._nav_buttons: dict[str, QPushButton] = {}
        self._page_indices: dict[str, int] = {}
        self._shutting_down: bool = False
        self._shutdown_completed: bool = False

        self._shutdown_poll_timer = QTimer(self)
        self._shutdown_poll_timer.setInterval(50)
        self._shutdown_poll_timer.timeout.connect(self._poll_deferred_shutdown)

        self._periodic_sync_timer = QTimer(self)
        self._periodic_sync_timer.setInterval(self._periodic_sync_interval_ms)
        self._periodic_sync_timer.timeout.connect(self.trigger_periodic_sync)

        self.setWindowTitle("Face Attendance System")
        self.resize(1200, 800)
        self.build_ui()
        if self._coordinator is not None and self._enable_periodic_sync:
            self._periodic_sync_timer.start()

    def trigger_periodic_sync(self) -> bool:
        """Start a non-overlapping background periodic sync if initialized and not shutting down."""
        if self._shutting_down or self._coordinator is None:
            return False
        if not hasattr(self, "sync_status_page"):
            return False
        return self.sync_status_page.start_sync("periodic_sync")

    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def register_worker(self, worker: QThread) -> None:
        """Track active background QThread workers so closeEvent can wait safely."""
        if self._shutting_down:
            return
        if worker not in self._active_workers:
            self._active_workers.append(worker)
            worker.finished.connect(lambda w=worker: self._unregister_worker(w))

    def _unregister_worker(self, worker: QThread) -> None:
        if worker in self._active_workers and not worker.isRunning():
            self._active_workers.remove(worker)

    def build_ui(self) -> None:
        central_widget = QWidget()
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ── Sidebar ────────────────────────────────────────────────────────────
        sidebar = QWidget()
        sidebar.setFixedWidth(220)
        sidebar.setStyleSheet("background-color: #16213e; color: #e2e8f0;")
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(12, 20, 12, 20)
        sidebar_layout.setSpacing(8)

        brand = QLabel("Face Attendance")
        brand.setStyleSheet("font-size: 18px; font-weight: bold; padding: 8px 4px;")
        sidebar_layout.addWidget(brand)

        for label, key in self.NAV_ITEMS:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setObjectName(f"nav_{key}")
            btn.setStyleSheet(
                """
                QPushButton {
                    text-align: left;
                    padding: 10px 12px;
                    border: none;
                    border-radius: 6px;
                    color: #cbd5e1;
                }
                QPushButton:checked {
                    background-color: #0f3460;
                    color: #ffffff;
                    font-weight: bold;
                }
                """
            )
            btn.clicked.connect(lambda _checked=False, k=key: self.navigate_to(k))
            sidebar_layout.addWidget(btn)
            self._nav_buttons[key] = btn

        sidebar_layout.addStretch()
        root_layout.addWidget(sidebar)

        # ── Content Stack ──────────────────────────────────────────────────────
        self.stack = QStackedWidget()

        self.dashboard_page = DashboardPage(
            auto_load=False,
            coordinator=self._coordinator,
            attendance_api=self._attendance_api,
            login_controller=self._login_controller,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.attendance_page = AttendancePage(
            coordinator=self._coordinator,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.students_page = StudentsPage(
            students_api=self._students_api,
            login_controller=self._login_controller,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.registration_page = FaceRegistrationPage(
            students_api=self._students_api,
            camera_service=self._camera_service,
            login_controller=self._login_controller,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.history_page = AttendanceHistoryPage(
            attendance_api=self._attendance_api,
            students_api=self._students_api,
            local_db=self._local_db,
            login_controller=self._login_controller,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.sync_status_page = DeviceSyncStatusPage(
            coordinator=self._coordinator,
            local_db=self._local_db,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.device_setup_page = DeviceSetupPage(
            enrollment_service=self._enrollment_service,
            local_db=self._local_db,
            register_worker_fn=self.register_worker,
            is_shutting_down_fn=self.is_shutting_down,
        )
        self.settings_page = SettingsPage(
            coordinator=self._coordinator,
            local_db=self._local_db,
        )
        self.settings_page.device_disconnected.connect(
            self.sync_status_page.refresh_from_local
        )
        self.settings_page.device_disconnected.connect(
            self.dashboard_page.refresh_device_status
        )

        self.device_setup_page.device_enrolled.connect(
            lambda _res: self.sync_status_page.refresh_from_local()
        )
        self.device_setup_page.secret_provisioned.connect(
            self.sync_status_page.refresh_from_local
        )
        self.sync_status_page.sync_status_changed.connect(
            self.attendance_page.refresh_displayed_metadata
        )
        self.sync_status_page.sync_status_changed.connect(
            self.attendance_page.refresh_status
        )
        self.students_page.register_face_requested.connect(self.open_face_registration)

        pages = [
            ("dashboard", self.dashboard_page),
            ("attendance", self.attendance_page),
            ("students", self.students_page),
            ("registration", self.registration_page),
            ("history", self.history_page),
            ("sync_status", self.sync_status_page),
            ("device_setup", self.device_setup_page),
            ("settings", self.settings_page),
        ]
        for key, widget in pages:
            idx = self.stack.addWidget(widget)
            self._page_indices[key] = idx

        root_layout.addWidget(self.stack)
        self.setCentralWidget(central_widget)
        self.navigate_to("dashboard")

    def open_face_registration(self, student: dict) -> None:
        self.registration_page.preselect_student(student)
        self.navigate_to("registration")

    def navigate_to(self, key: str) -> None:
        if self._shutting_down:
            return
        if key not in self._page_indices:
            raise ValueError(f"Unknown navigation page: {key!r}")
        if key != "attendance" and hasattr(self, "attendance_page"):
            self.attendance_page.stop_recognition()
        if key != "registration" and hasattr(self, "registration_page"):
            self.registration_page.stop_camera()

        self.stack.setCurrentIndex(self._page_indices[key])
        for btn_key, btn in self._nav_buttons.items():
            btn.setChecked(btn_key == key)
        if key == "dashboard":
            self.dashboard_page.refresh_device_status()
        elif key == "attendance":
            self.attendance_page.on_page_entered()
        elif key == "students":
            self.students_page.on_page_entered()
        elif key == "registration":
            self.registration_page.on_page_entered()
        elif key == "history":
            self.history_page.load_filters()
            self.history_page.load_history()
        elif key == "sync_status":
            self.sync_status_page.refresh_from_local()
        elif key == "device_setup":
            self.device_setup_page.refresh_device_status()
        elif key == "settings":
            self.settings_page.refresh()

    def _stop_and_wait_workers(self, timeout_ms: int) -> list[QThread]:
        still_running: list[QThread] = []
        for worker in list(self._active_workers):
            try:
                if worker.isRunning():
                    if hasattr(worker, "stop"):
                        worker.stop()
                    worker.requestInterruption()
                    worker.quit()
                    stopped = worker.wait(timeout_ms)
                    if not stopped or worker.isRunning():
                        still_running.append(worker)
                        continue
                if worker in self._active_workers:
                    self._active_workers.remove(worker)
            except Exception as exc:
                logger.warning("Error stopping worker during shutdown: %s", exc)
                if worker.isRunning():
                    still_running.append(worker)
        return still_running

    def _finalize_shutdown(self) -> None:
        if self._shutdown_completed:
            return
        self._shutdown_completed = True
        if self._periodic_sync_timer.isActive():
            self._periodic_sync_timer.stop()
        if self._shutdown_poll_timer.isActive():
            self._shutdown_poll_timer.stop()

        if self._coordinator is not None:
            try:
                self._coordinator.shutdown()
            except Exception as exc:
                logger.warning("Error shutting down DeviceCoordinator: %s", exc)

        if self._local_db is not None and hasattr(self._local_db, "close"):
            try:
                self._local_db.close()
            except Exception as exc:
                logger.warning("Error closing LocalDatabase: %s", exc)

    def _poll_deferred_shutdown(self) -> None:
        still_running = [w for w in list(self._active_workers) if w.isRunning()]
        if not still_running:
            self._active_workers.clear()
            self._finalize_shutdown()
            self.close()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._shutdown_completed:
            event.accept()
            super().closeEvent(event)
            return

        if not self._shutting_down:
            self._shutting_down = True
            if self._periodic_sync_timer.isActive():
                self._periodic_sync_timer.stop()
            for page_attr in ("dashboard_page", "attendance_page", "students_page", "registration_page", "history_page", "sync_status_page", "device_setup_page"):
                page = getattr(self, page_attr, None)
                if page is not None and hasattr(page, "begin_shutdown"):
                    try:
                        page.begin_shutdown()
                    except Exception as exc:
                        logger.warning("Error preparing %s shutdown: %s", page_attr, exc)

        if hasattr(self, "attendance_page"):
            try:
                self.attendance_page.stop_recognition()
            except Exception as exc:
                logger.warning("Error stopping AttendancePage during shutdown: %s", exc)
        if hasattr(self, "registration_page"):
            try:
                self.registration_page.stop_camera()
            except Exception as exc:
                logger.warning("Error stopping FaceRegistrationPage during shutdown: %s", exc)

        still_running = self._stop_and_wait_workers(self._shutdown_wait_ms)
        if still_running:
            logger.warning(
                "Deferring window close: %d worker thread(s) still running after %d ms",
                len(still_running),
                self._shutdown_wait_ms,
            )
            if not self._shutdown_poll_timer.isActive():
                self._shutdown_poll_timer.start()
            event.ignore()
            return

        self._finalize_shutdown()
        event.accept()
        super().closeEvent(event)
