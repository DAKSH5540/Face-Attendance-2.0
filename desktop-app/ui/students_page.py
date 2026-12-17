from typing import Any, Callable, Optional

from api.students_api import (
    HumanAuthRequiredError,
    StudentsAPI,
)
from controllers.login_controller import LoginController
from core.session import Session
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from ui.login_window import AdminLoginDialog
from ui.workers import HumanApiWorker


class StudentFormDialog(QDialog):
    """Dialog for adding or editing a student using exact backend StudentCreate/StudentUpdate schemas."""

    def __init__(
        self,
        *,
        classes: list[dict[str, Any]],
        sections: list[dict[str, Any]],
        student: Optional[dict[str, Any]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._classes = classes
        self._sections = sections
        self._student = student
        self._payload: Optional[dict[str, Any]] = None

        self.setWindowTitle("Edit Student" if student is not None else "Add Student")
        self.setMinimumWidth(420)
        self._build_ui()
        self._populate_initial_values()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        form = QFormLayout()
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Full name")
        self.roll_number_input = QLineEdit()
        self.roll_number_input.setPlaceholderText("Roll number")

        self.class_combo = QComboBox()
        for cls in self._classes:
            self.class_combo.addItem(str(cls.get("name", cls.get("id"))), cls.get("id"))
        self.class_combo.currentIndexChanged.connect(self._on_class_changed)

        self.section_combo = QComboBox()

        self.parent_name_input = QLineEdit()
        self.parent_name_input.setPlaceholderText("Optional")
        self.parent_phone_input = QLineEdit()
        self.parent_phone_input.setPlaceholderText("Optional")

        form.addRow("Student Name *:", self.name_input)
        form.addRow("Roll Number *:", self.roll_number_input)
        form.addRow("Class *:", self.class_combo)
        form.addRow("Section *:", self.section_combo)
        form.addRow("Parent Name:", self.parent_name_input)
        form.addRow("Parent Phone:", self.parent_phone_input)
        layout.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #dc2626;")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        self.save_btn = QPushButton("Save" if self._student is not None else "Create Student")
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addStretch()
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.save_btn)
        layout.addLayout(btn_row)

    def _populate_sections_for_class(self, class_id: Optional[int]) -> None:
        self.section_combo.clear()
        if class_id is None:
            return
        for sec in self._sections:
            if sec.get("class_id") == class_id:
                self.section_combo.addItem(str(sec.get("name", sec.get("id"))), sec.get("id"))

    def _on_class_changed(self) -> None:
        self._populate_sections_for_class(self.class_combo.currentData())

    def _populate_initial_values(self) -> None:
        if self._student is not None:
            self.name_input.setText(str(self._student.get("name") or ""))
            self.roll_number_input.setText(str(self._student.get("roll_number") or ""))
            self.parent_name_input.setText(str(self._student.get("parent_name") or ""))
            self.parent_phone_input.setText(str(self._student.get("parent_phone") or ""))

            target_class_id = self._student.get("class_id")
            idx = self.class_combo.findData(target_class_id)
            if idx >= 0:
                self.class_combo.setCurrentIndex(idx)

            self._populate_sections_for_class(self.class_combo.currentData())
            target_section_id = self._student.get("section_id")
            sec_idx = self.section_combo.findData(target_section_id)
            if sec_idx >= 0:
                self.section_combo.setCurrentIndex(sec_idx)
        else:
            self._populate_sections_for_class(self.class_combo.currentData())

    def validate_and_build_payload(self) -> Optional[dict[str, Any]]:
        name = self.name_input.text().strip()
        roll_number = self.roll_number_input.text().strip()
        class_id = self.class_combo.currentData()
        section_id = self.section_combo.currentData()

        if not name:
            self._show_error("Student name is required.")
            return None
        if not roll_number:
            self._show_error("Roll number is required.")
            return None
        if class_id is None:
            self._show_error("Class selection is required.")
            return None
        if section_id is None:
            self._show_error("Section selection is required.")
            return None

        self._show_error("")
        parent_name = self.parent_name_input.text().strip() or None
        parent_phone = self.parent_phone_input.text().strip() or None
        self._payload = {
            "name": name,
            "roll_number": roll_number,
            "class_id": int(class_id),
            "section_id": int(section_id),
            "parent_name": parent_name,
            "parent_phone": parent_phone,
        }
        return self._payload

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _on_save_clicked(self) -> None:
        if self.validate_and_build_payload() is not None:
            self.accept()

    @property
    def payload(self) -> Optional[dict[str, Any]]:
        return self._payload


class StudentsPage(QWidget):
    """Tenant-scoped Student Management page backed by human-authenticated StudentsAPI."""

    PAGE_SIZE = 10
    register_face_requested = Signal(dict)

    def __init__(
        self,
        *,
        students_api: Optional[StudentsAPI] = None,
        login_controller: Optional[LoginController] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._students_api = students_api or StudentsAPI()
        self._login_controller = login_controller or LoginController()
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn

        self._active_worker: Optional[HumanApiWorker] = None
        self._shutting_down: bool = False
        self._current_page: int = 1
        self._classes: list[dict[str, Any]] = []
        self._sections: list[dict[str, Any]] = []
        self._students: list[dict[str, Any]] = []

        self._build_ui()
        self._refresh_auth_banner()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)

        # ── Header + Auth Bar ──────────────────────────────────────────────────
        header_row = QHBoxLayout()
        title = QLabel("Student Management")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        header_row.addWidget(title)
        header_row.addStretch()

        self.auth_status_label = QLabel("Admin: Not Signed In")
        header_row.addWidget(self.auth_status_label)
        self.auth_btn = QPushButton("Sign In")
        self.auth_btn.clicked.connect(self._on_auth_btn_clicked)
        header_row.addWidget(self.auth_btn)
        layout.addLayout(header_row)

        # ── Search & Actions ───────────────────────────────────────────────────
        controls = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search by student name or roll number...")
        self.search_input.returnPressed.connect(self._on_search_clicked)
        controls.addWidget(self.search_input, stretch=2)

        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self._on_search_clicked)
        controls.addWidget(self.search_btn)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.load_students_and_metadata)
        controls.addWidget(self.refresh_btn)

        self.add_btn = QPushButton("Add Student")
        self.add_btn.clicked.connect(self._on_add_clicked)
        controls.addWidget(self.add_btn)

        self.edit_btn = QPushButton("Edit Student")
        self.edit_btn.clicked.connect(self._on_edit_clicked)
        controls.addWidget(self.edit_btn)

        self.deactivate_btn = QPushButton("Deactivate Student")
        self.deactivate_btn.clicked.connect(self._on_deactivate_clicked)
        controls.addWidget(self.deactivate_btn)

        self.register_face_btn = QPushButton("Register Face")
        self.register_face_btn.clicked.connect(self._on_register_face_clicked)
        controls.addWidget(self.register_face_btn)
        layout.addLayout(controls)

        # ── Student Table (No parent_phone column) ─────────────────────────────
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["ID", "Roll No", "Name", "Class", "Section", "Status"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, stretch=1)

        # ── Pagination & Status ────────────────────────────────────────────────
        footer = QHBoxLayout()
        self.prev_page_btn = QPushButton("Previous")
        self.prev_page_btn.clicked.connect(self._on_prev_page)
        self.page_label = QLabel("Page 1")
        self.next_page_btn = QPushButton("Next")
        self.next_page_btn.clicked.connect(self._on_next_page)

        footer.addWidget(self.prev_page_btn)
        footer.addWidget(self.page_label)
        footer.addWidget(self.next_page_btn)
        footer.addStretch()
        layout.addLayout(footer)

        self.status_label = QLabel("Sign in as an Institute Admin to view and manage students.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        worker = self._active_worker
        if worker is not None:
            for sig in (worker.finished_ok, worker.failed):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass

    def _refresh_auth_banner(self) -> None:
        is_auth = Session.is_authenticated()
        if is_auth and Session.user:
            role = Session.user.get("role") or "USER"
            email = Session.user.get("email") or "Admin"
            self.auth_status_label.setText(f"Signed in: {email} ({role})")
            self.auth_btn.setText("Sign Out")
        else:
            self.auth_status_label.setText("Admin: Not Signed In")
            self.auth_btn.setText("Sign In")

        is_admin = is_auth and (Session.user or {}).get("role") == "INSTITUTE_ADMIN"
        self.add_btn.setEnabled(is_admin)
        self.edit_btn.setEnabled(is_admin)
        self.deactivate_btn.setEnabled(is_admin)
        self.register_face_btn.setEnabled(is_admin)
        self.search_btn.setEnabled(is_auth)
        self.refresh_btn.setEnabled(is_auth)
        self.prev_page_btn.setEnabled(is_auth and self._current_page > 1)
        self.next_page_btn.setEnabled(is_auth and len(self._students) >= self.PAGE_SIZE)

    def on_page_entered(self) -> None:
        self._refresh_auth_banner()
        if Session.is_authenticated():
            self.load_students_and_metadata()
        else:
            self.status_label.setText("Sign in as an Institute Admin to view and manage students.")

    def _prompt_login(self) -> bool:
        dlg = AdminLoginDialog(
            login_controller=self._login_controller,
            register_worker_fn=self._register_worker_fn,
            is_shutting_down_fn=self._is_shutting_down_fn,
            parent=self,
        )
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        self._refresh_auth_banner()
        if accepted and Session.is_authenticated():
            self.load_students_and_metadata()
        return accepted

    def _on_auth_btn_clicked(self) -> None:
        if Session.is_authenticated():
            self._login_controller.logout()
            self._students = []
            self._classes = []
            self._sections = []
            self._render_table()
            self._refresh_auth_banner()
            self.status_label.setText("Signed out. Sign in to manage students.")
            return
        self._prompt_login()

    def _start_worker(
        self,
        fn: Callable[[], Any],
        on_ok: Callable[[Any], None],
        loading_msg: str,
    ) -> bool:
        if self._is_shutting_down():
            return False
        if self._active_worker is not None and self._active_worker.isRunning():
            return False
        self.status_label.setText(loading_msg)
        worker = HumanApiWorker(fn, parent=self)
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(lambda res: self._on_worker_ok(res, on_ok))
        worker.failed.connect(self._on_worker_failed)
        worker.start()
        return True

    def _on_worker_ok(self, result: Any, callback: Callable[[Any], None]) -> None:
        if self._is_shutting_down():
            return
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        callback(result)

    def _on_worker_failed(self, code: str, message: str) -> None:
        if self._is_shutting_down():
            return
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        if code == HumanAuthRequiredError.__name__ or not Session.is_authenticated():
            Session.clear()
            self._refresh_auth_banner()
            self.status_label.setText(f"Authentication required: {message}")
            return
        self.status_label.setText(f"Error: {message}")

    def load_students_and_metadata(self) -> bool:
        if not Session.is_authenticated():
            self._refresh_auth_banner()
            self.status_label.setText("Sign in as an Institute Admin to view and manage students.")
            return False

        search = self.search_input.text().strip() or None
        page = self._current_page
        limit = self.PAGE_SIZE

        def _fetch():
            classes = self._students_api.list_classes()
            sections = self._students_api.list_sections()
            students = self._students_api.list_students(search=search, page=page, limit=limit)
            return {"classes": classes, "sections": sections, "students": students}

        return self._start_worker(_fetch, self._on_data_loaded, "Loading students...")

    def _on_data_loaded(self, data: dict[str, Any]) -> None:
        self._classes = data.get("classes", [])
        self._sections = data.get("sections", [])
        self._students = data.get("students", [])
        self._render_table()
        self._refresh_auth_banner()
        if not self._students:
            self.status_label.setText("No students found.")
        else:
            self.status_label.setText(f"Loaded {len(self._students)} student(s) (Page {self._current_page}).")

    def _render_table(self) -> None:
        class_names = {c.get("id"): str(c.get("name", c.get("id"))) for c in self._classes}
        section_names = {s.get("id"): str(s.get("name", s.get("id"))) for s in self._sections}

        self.table.setRowCount(len(self._students))
        for row_idx, st in enumerate(self._students):
            values = [
                str(st.get("id", "")),
                str(st.get("roll_number", "")),
                str(st.get("name", "")),
                class_names.get(st.get("class_id"), str(st.get("class_id", ""))),
                section_names.get(st.get("section_id"), str(st.get("section_id", ""))),
                str(st.get("status", "ACTIVE")),
            ]
            for col_idx, val in enumerate(values):
                self.table.setItem(row_idx, col_idx, QTableWidgetItem(val))
        self.page_label.setText(f"Page {self._current_page}")

    def selected_student(self) -> Optional[dict[str, Any]]:
        row = self.table.currentRow()
        if row < 0 and self.table.selectionModel() is not None:
            selected_rows = self.table.selectionModel().selectedRows()
            if selected_rows:
                row = selected_rows[0].row()
        if row < 0 or row >= len(self._students):
            return None
        return self._students[row]

    def _on_search_clicked(self) -> None:
        self._current_page = 1
        self.load_students_and_metadata()

    def _on_prev_page(self) -> None:
        if self._current_page > 1:
            self._current_page -= 1
            self.load_students_and_metadata()

    def _on_next_page(self) -> None:
        if len(self._students) >= self.PAGE_SIZE:
            self._current_page += 1
            self.load_students_and_metadata()

    def _on_add_clicked(self) -> None:
        if not Session.is_authenticated():
            if not self._prompt_login():
                return
        dlg = StudentFormDialog(
            classes=self._classes,
            sections=self._sections,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload is not None:
            self.submit_create_student(dlg.payload)

    def submit_create_student(self, payload: dict[str, Any]) -> bool:
        return self._start_worker(
            lambda: self._students_api.create_student(**payload),
            lambda _res: self._on_mutation_success("Student created successfully."),
            "Creating student...",
        )

    def _on_edit_clicked(self) -> None:
        if not Session.is_authenticated():
            if not self._prompt_login():
                return
        st = self.selected_student()
        if st is None:
            self.status_label.setText("Select a student to edit.")
            return
        dlg = StudentFormDialog(
            classes=self._classes,
            sections=self._sections,
            student=st,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload is not None:
            self.submit_update_student(int(st["id"]), dlg.payload)

    def submit_update_student(self, student_id: int, payload: dict[str, Any]) -> bool:
        return self._start_worker(
            lambda: self._students_api.update_student(student_id, **payload),
            lambda _res: self._on_mutation_success("Student updated successfully."),
            "Updating student...",
        )

    def _confirm_deactivate(self, student: dict[str, Any]) -> bool:
        reply = QMessageBox.question(
            self,
            "Deactivate Student",
            (
                f"Deactivate student {student.get('name')} (Roll No: {student.get('roll_number')})?\n\n"
                "Deactivation prevents this student from participating in future attendance recognition "
                "while preserving existing attendance records."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _on_deactivate_clicked(self) -> None:
        if not Session.is_authenticated():
            if not self._prompt_login():
                return
        st = self.selected_student()
        if st is None:
            self.status_label.setText("Select a student to deactivate.")
            return
        if not self._confirm_deactivate(st):
            return
        self.submit_deactivate_student(int(st["id"]))

    def submit_deactivate_student(self, student_id: int) -> bool:
        return self._start_worker(
            lambda: self._students_api.deactivate_student(student_id),
            lambda _res: self._on_mutation_success("Student deactivated successfully."),
            "Deactivating student...",
        )

    def _on_register_face_clicked(self) -> None:
        if not Session.is_authenticated():
            if not self._prompt_login():
                return
        st = self.selected_student()
        if st is None:
            self.status_label.setText("Select a student to register their face.")
            return
        self.register_face_requested.emit(st)

    def _on_mutation_success(self, message: str) -> None:
        self.status_label.setText(message)
        self.load_students_and_metadata()
