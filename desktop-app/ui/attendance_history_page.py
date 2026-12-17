import csv
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from api.attendance_api import AttendanceAPI
from api.students_api import HumanAuthRequiredError, StudentsAPI
from controllers.login_controller import LoginController
from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFileDialog,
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
from services.local_db import LocalDatabase
from ui.login_window import LoginWindow
from ui.workers import HumanApiWorker


class AttendanceHistoryPage(QWidget):
    """Attendance history view combining server-confirmed records and local pending queue."""

    def __init__(
        self,
        *,
        attendance_api: Optional[AttendanceAPI] = None,
        students_api: Optional[StudentsAPI] = None,
        local_db: Optional[LocalDatabase] = None,
        login_controller: Optional[LoginController] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._attendance_api = attendance_api or AttendanceAPI()
        self._students_api = students_api or StudentsAPI()
        self._local_db = local_db
        self._login_controller = login_controller
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._active_worker: Optional[HumanApiWorker] = None
        self._shutting_down = False
        self._displayed_rows: list[dict[str, Any]] = []
        self._classes: list[dict[str, Any]] = []
        self._sections: list[dict[str, Any]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)

        header_row = QHBoxLayout()
        title = QLabel("Attendance History")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        header_row.addWidget(title)
        header_row.addStretch()

        self.sign_in_btn = QPushButton("Admin Sign In")
        self.sign_in_btn.clicked.connect(self._prompt_login)
        self.export_btn = QPushButton("Export CSV")
        self.export_btn.clicked.connect(self.export_csv)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.load_history)
        header_row.addWidget(self.sign_in_btn)
        header_row.addWidget(self.export_btn)
        header_row.addWidget(self.refresh_btn)
        layout.addLayout(header_row)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Date:"))
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("yyyy-MM-dd")
        filter_row.addWidget(self.date_edit)

        filter_row.addWidget(QLabel("Class:"))
        self.class_combo = QComboBox()
        self.class_combo.addItem("All Classes", None)
        self.class_combo.currentIndexChanged.connect(self._on_class_changed)
        filter_row.addWidget(self.class_combo)

        filter_row.addWidget(QLabel("Section:"))
        self.section_combo = QComboBox()
        self.section_combo.addItem("All Sections", None)
        filter_row.addWidget(self.section_combo)

        self.apply_btn = QPushButton("Apply Filters")
        self.apply_btn.clicked.connect(self.load_history)
        filter_row.addWidget(self.apply_btn)
        filter_row.addStretch()
        layout.addLayout(filter_row)

        self.status_label = QLabel("Click Refresh to load attendance history.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            [
                "Sync Status",
                "Roll Number",
                "Student Name",
                "Class",
                "Section",
                "Check-in Time",
                "Confidence",
            ]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        layout.addWidget(self.table)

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
            self.load_filters()
            self.load_history()

    def load_filters(self) -> None:
        if self._is_shutting_down():
            return
        try:
            self._classes = self._students_api.list_classes()
            self.class_combo.blockSignals(True)
            self.class_combo.clear()
            self.class_combo.addItem("All Classes", None)
            for cls in self._classes:
                self.class_combo.addItem(str(cls.get("name", "")), cls.get("id"))
            self.class_combo.blockSignals(False)
            self._on_class_changed()
        except Exception:
            pass

    def _on_class_changed(self) -> None:
        class_id = self.class_combo.currentData()
        self.section_combo.clear()
        self.section_combo.addItem("All Sections", None)
        if class_id is None:
            return
        try:
            self._sections = self._students_api.list_sections(class_id=class_id)
            for sec in self._sections:
                self.section_combo.addItem(str(sec.get("name", "")), sec.get("id"))
        except Exception:
            pass

    def _collect_local_pending_rows(self, selected_date: str) -> list[dict[str, Any]]:
        if self._local_db is None:
            return []
        conn = self._local_db._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM attendance_queue
                WHERE sync_status IN ('PENDING', 'TERMINAL_REJECTED')
                ORDER BY local_seq DESC
                LIMIT 200
                """
            ).fetchall()
        finally:
            conn.close()

        meta_map: dict[int, dict[str, Any]] = {}
        try:
            meta_map = self._local_db.get_all_student_metadata()
        except Exception:
            meta_map = {}

        result: list[dict[str, Any]] = []
        for row in rows:
            evt_time = str(row["device_event_time_utc"] or "")
            if selected_date and not evt_time.startswith(selected_date):
                # Compare UTC date prefix when available
                try:
                    dt = datetime.fromisoformat(evt_time.replace("Z", "+00:00"))
                    if dt.astimezone(timezone.utc).date().isoformat() != selected_date:
                        continue
                except ValueError:
                    continue
            sid = int(row["student_id"])
            meta = meta_map.get(sid) or {}
            status_text = (
                "Local Pending"
                if row["sync_status"] == "PENDING"
                else f"Local Rejected ({row['server_outcome'] or 'Error'})"
            )
            conf = row["confidence_score"]
            result.append(
                {
                    "source_status": status_text,
                    "roll_number": str(meta.get("roll_number") or "-"),
                    "student_name": str(meta.get("student_name") or f"Student #{sid}"),
                    "class_name": str(meta.get("class_name") or "-"),
                    "section_name": str(meta.get("section_name") or "-"),
                    "check_in_time": evt_time,
                    "confidence": f"{conf:.2f}" if isinstance(conf, (int, float)) else "-",
                }
            )
        return result

    def load_history(self) -> None:
        if self._is_shutting_down():
            return
        if self._active_worker is not None and self._active_worker.isRunning():
            return

        selected_date = self.date_edit.date().toString("yyyy-MM-dd")
        class_id = self.class_combo.currentData()
        section_id = self.section_combo.currentData()

        self.status_label.setText("Loading attendance history...")
        self.refresh_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)

        local_rows = self._collect_local_pending_rows(selected_date)

        def _fetch():
            server_data = self._attendance_api.list_attendance(
                attendance_date=selected_date,
                class_id=class_id,
                section_id=section_id,
                page=1,
                limit=100,
            )
            return server_data, local_rows

        worker = HumanApiWorker(_fetch)
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(self._on_loaded)
        worker.failed.connect(lambda exc: self._on_load_failed(exc, local_rows))
        worker.start()

    def _on_loaded(self, payload: tuple[dict[str, Any], list[dict[str, Any]]]) -> None:
        self.refresh_btn.setEnabled(True)
        self.apply_btn.setEnabled(True)
        server_data, local_rows = payload
        items = server_data.get("items") or []

        combined: list[dict[str, Any]] = list(local_rows)
        for item in items:
            conf = item.get("confidence_score")
            combined.append(
                {
                    "source_status": "Server Confirmed",
                    "roll_number": str(item.get("roll_number") or "-"),
                    "student_name": str(item.get("student_name") or "-"),
                    "class_name": str(item.get("class_name") or "-"),
                    "section_name": str(item.get("section_name") or "-"),
                    "check_in_time": str(item.get("check_in_time") or "-"),
                    "confidence": f"{conf:.2f}" if isinstance(conf, (int, float)) else "-",
                }
            )
        self._populate_table(combined)
        if not combined:
            self.status_label.setText("No attendance records found for the selected filters.")
        else:
            self.status_label.setText(
                f"Showing {len(combined)} record(s) ({len(local_rows)} local pending/rejected, {len(items)} server confirmed)."
            )

    def _on_load_failed(self, exc: Exception, local_rows: list[dict[str, Any]]) -> None:
        self.refresh_btn.setEnabled(True)
        self.apply_btn.setEnabled(True)
        self._populate_table(local_rows)
        if isinstance(exc, HumanAuthRequiredError):
            self.status_label.setText(
                f"Admin sign-in required to load server history. Showing {len(local_rows)} local record(s)."
            )
        else:
            self.status_label.setText(
                f"Failed to load server history: {exc}. Showing {len(local_rows)} local record(s)."
            )

    def _populate_table(self, rows: list[dict[str, Any]]) -> None:
        self._displayed_rows = rows
        self.table.setRowCount(len(rows))
        cols = [
            "source_status",
            "roll_number",
            "student_name",
            "class_name",
            "section_name",
            "check_in_time",
            "confidence",
        ]
        for r_idx, row in enumerate(rows):
            for c_idx, key in enumerate(cols):
                self.table.setItem(r_idx, c_idx, QTableWidgetItem(str(row.get(key, ""))))

    def export_csv(self, file_path: Optional[str] = None) -> Optional[str]:
        if not self._displayed_rows:
            QMessageBox.information(self, "Export CSV", "No attendance rows to export.")
            return None
        target = file_path
        if not target:
            target, _ = QFileDialog.getSaveFileName(
                self,
                "Export Attendance History",
                f"attendance_{self.date_edit.date().toString('yyyy-MM-dd')}.csv",
                "CSV Files (*.csv)",
            )
        if not target:
            return None
        with open(target, "w", newline="", encoding="utf-8") as fp:
            writer = csv.writer(fp)
            writer.writerow(
                [
                    "Sync Status",
                    "Roll Number",
                    "Student Name",
                    "Class",
                    "Section",
                    "Check-in Time",
                    "Confidence",
                ]
            )
            for row in self._displayed_rows:
                writer.writerow(
                    [
                        row.get("source_status", ""),
                        row.get("roll_number", ""),
                        row.get("student_name", ""),
                        row.get("class_name", ""),
                        row.get("section_name", ""),
                        row.get("check_in_time", ""),
                        row.get("confidence", ""),
                    ]
                )
        self.status_label.setText(f"Exported {len(self._displayed_rows)} row(s) to {target}.")
        return target
