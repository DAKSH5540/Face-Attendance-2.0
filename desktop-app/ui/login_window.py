from typing import Any, Callable, Optional

from controllers.login_controller import LoginController
from core.session import Session
from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from ui.workers import HumanApiWorker


class AdminLoginDialog(QDialog):
    """PySide6 dialog for human Institute Admin authentication and institute selection."""

    authenticated = Signal(dict)
    signed_out = Signal()

    def __init__(
        self,
        *,
        login_controller: Optional[LoginController] = None,
        register_worker_fn: Optional[Callable[[Any], None]] = None,
        is_shutting_down_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._controller = login_controller or LoginController()
        self._register_worker_fn = register_worker_fn
        self._is_shutting_down_fn = is_shutting_down_fn
        self._active_worker: Optional[HumanApiWorker] = None
        self._selection_token: Optional[str] = None
        self._shutting_down: bool = False

        self.setWindowTitle("Institute Admin Sign In")
        self.setMinimumWidth(400)
        self._build_ui()
        self._refresh_auth_view()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self.status_label = QLabel("Sign in with your Institute Admin account.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        form = QFormLayout()
        self.email_input = QLineEdit()
        self.email_input.setPlaceholderText("admin@institute.edu")
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_input.setPlaceholderText("Password")

        form.addRow("Email:", self.email_input)
        form.addRow("Password:", self.password_input)
        layout.addLayout(form)

        # Multi-institute selection container (hidden until required)
        self.institute_container = QWidget()
        inst_layout = QFormLayout(self.institute_container)
        inst_layout.setContentsMargins(0, 0, 0, 0)
        self.institute_combo = QComboBox()
        inst_layout.addRow("Select Institute:", self.institute_combo)
        self.confirm_institute_btn = QPushButton("Confirm Institute")
        self.confirm_institute_btn.clicked.connect(self._on_confirm_institute_clicked)
        inst_layout.addRow(self.confirm_institute_btn)
        self.institute_container.setVisible(False)
        layout.addWidget(self.institute_container)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #dc2626;")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.loading_label = QLabel("")
        self.loading_label.setVisible(False)
        layout.addWidget(self.loading_label)

        btn_row = QHBoxLayout()
        self.sign_in_btn = QPushButton("Sign In")
        self.sign_in_btn.clicked.connect(self._on_sign_in_clicked)
        self.sign_out_btn = QPushButton("Sign Out")
        self.sign_out_btn.clicked.connect(self._on_sign_out_clicked)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)

        btn_row.addWidget(self.sign_in_btn)
        btn_row.addWidget(self.sign_out_btn)
        btn_row.addStretch()
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

    def _refresh_auth_view(self) -> None:
        is_auth = Session.is_authenticated()
        self.sign_out_btn.setVisible(is_auth)
        self.sign_in_btn.setVisible(not is_auth)
        self.email_input.setEnabled(not is_auth)
        self.password_input.setEnabled(not is_auth)
        if is_auth and Session.user:
            inst_name = Session.user.get("institute_name") or f"Institute #{Session.user.get('institute_id')}"
            role = Session.user.get("role") or "USER"
            self.status_label.setText(
                f"Signed in as {Session.user.get('email')} ({role} — {inst_name})"
            )
        else:
            self.status_label.setText("Sign in with your Institute Admin account.")

    def _set_loading(self, loading: bool, message: str = "") -> None:
        self.loading_label.setText(message)
        self.loading_label.setVisible(loading)
        self.sign_in_btn.setEnabled(not loading)
        self.confirm_institute_btn.setEnabled(not loading)

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or (
            self._is_shutting_down_fn is not None and self._is_shutting_down_fn()
        )

    def _start_worker(self, fn: Callable[[], Any], on_ok: Callable[[Any], None], loading_msg: str) -> None:
        if self._is_shutting_down():
            return
        if self._active_worker is not None and self._active_worker.isRunning():
            return
        self._show_error("")
        self._set_loading(True, loading_msg)
        worker = HumanApiWorker(fn, parent=self)
        self._active_worker = worker
        if self._register_worker_fn is not None:
            self._register_worker_fn(worker)
        worker.finished_ok.connect(lambda res: self._handle_worker_ok(res, on_ok))
        worker.failed.connect(self._handle_worker_failed)
        worker.start()

    def _handle_worker_ok(self, result: Any, callback: Callable[[Any], None]) -> None:
        if self._is_shutting_down():
            return
        self._set_loading(False)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        callback(result)

    def _handle_worker_failed(self, _code: str, message: str) -> None:
        if self._is_shutting_down():
            return
        self._set_loading(False)
        if self._active_worker is not None and not self._active_worker.isRunning():
            self._active_worker = None
        self._show_error(message)

    def _on_sign_in_clicked(self) -> None:
        email = self.email_input.text().strip()
        password = self.password_input.text()
        if not email:
            self._show_error("Email is required.")
            return
        if not password:
            self._show_error("Password is required.")
            return

        self._start_worker(
            lambda: self._controller.sign_in(email, password),
            self._on_login_result,
            "Signing in...",
        )

    def _on_login_result(self, result: dict[str, Any]) -> None:
        if result.get("status") == "select_institute":
            self._selection_token = result.get("selection_token")
            self.institute_combo.clear()
            for inst in result.get("institutes", []):
                label = f"{inst['name']} ({inst['role']})"
                self.institute_combo.addItem(label, inst["institute_id"])
            self.institute_container.setVisible(True)
            self.status_label.setText("Select an institute to continue:")
            return

        self.password_input.clear()
        self.institute_container.setVisible(False)
        self._selection_token = None
        self._refresh_auth_view()
        self.authenticated.emit(result.get("user", {}))
        self.accept()

    def _on_confirm_institute_clicked(self) -> None:
        if not self._selection_token:
            self._show_error("Institute selection session expired. Please sign in again.")
            self.institute_container.setVisible(False)
            return
        institute_id = self.institute_combo.currentData()
        if institute_id is None:
            self._show_error("Please select an institute.")
            return
        sel_token = self._selection_token
        self._start_worker(
            lambda: self._controller.select_institute(
                selection_token=sel_token, institute_id=int(institute_id)
            ),
            self._on_login_result,
            "Selecting institute...",
        )

    def _on_sign_out_clicked(self) -> None:
        self._controller.logout()
        self._selection_token = None
        self.institute_container.setVisible(False)
        self.password_input.clear()
        self._refresh_auth_view()
        self.signed_out.emit()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._shutting_down = True
        worker = self._active_worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            worker.quit()
            worker.wait(2000)
        super().closeEvent(event)


LoginWindow = AdminLoginDialog
