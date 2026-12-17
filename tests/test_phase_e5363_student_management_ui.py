import os
import sys
import unittest
from pathlib import Path
from typing import Union

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from api.students_api import StudentsAPI
from core.session import Session
from ui.main_window import MainWindow
from ui.students_page import StudentFormDialog, StudentsPage


class _FakeResponse:
    def __init__(self, status_code: int, payload: Union[dict, list]):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _CallbackTransport:
    def __init__(self, fn):
        self._fn = fn
        self.calls: list[dict] = []

    def request(self, method: str, url: str, *, json=None, headers=None, params=None, timeout: float = 15.0):
        self.calls.append(
            {"method": method, "url": url, "json": json, "headers": headers, "params": params}
        )
        return self._fn(method, url, json, headers, params)


def _pump_events_until(predicate, *, timeout_sec: float = 3.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bool(predicate())


class StudentManagementUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        Session.clear()

    def tearDown(self) -> None:
        Session.clear()

    def _sign_in_admin(self) -> None:
        Session.set(
            "human-admin-jwt",
            {"id": 1, "email": "admin@lpu.edu", "institute_id": 1, "role": "INSTITUTE_ADMIN"},
        )

    def _base_handler(self, students_store: list[dict]):
        classes = [{"id": 1, "name": "Class 10"}, {"id": 2, "name": "Class 11"}]
        sections = [
            {"id": 10, "class_id": 1, "name": "A"},
            {"id": 11, "class_id": 1, "name": "B"},
            {"id": 20, "class_id": 2, "name": "Science"},
        ]

        def handler(method, url, json_body, headers, params):
            self.assertEqual(headers["Authorization"], "Bearer human-admin-jwt")
            if method == "GET" and url.endswith("/classes"):
                return _FakeResponse(200, classes)
            if method == "GET" and url.endswith("/sections"):
                return _FakeResponse(200, sections)
            if method == "GET" and url.endswith("/students"):
                search = (params or {}).get("search", "").lower()
                page = int((params or {}).get("page", 1))
                limit = int((params or {}).get("limit", 10))
                filtered = [
                    s
                    for s in students_store
                    if not search
                    or search in s["name"].lower()
                    or search in s["roll_number"].lower()
                ]
                start = (page - 1) * limit
                return _FakeResponse(200, filtered[start : start + limit])
            if method == "POST" and url.endswith("/students"):
                if any(s["roll_number"] == json_body["roll_number"] for s in students_store):
                    return _FakeResponse(409, {"detail": "Roll number already exists in this institute"})
                new_st = {
                    "id": max([s["id"] for s in students_store], default=0) + 1,
                    **json_body,
                    "status": "ACTIVE",
                }
                students_store.append(new_st)
                return _FakeResponse(201, new_st)
            if method == "PUT" and "/students/" in url:
                sid = int(url.rsplit("/", 1)[-1])
                for s in students_store:
                    if s["id"] == sid:
                        s.update(json_body)
                        return _FakeResponse(200, s)
                return _FakeResponse(404, {"detail": "Student not found"})
            if method == "DELETE" and "/students/" in url:
                sid = int(url.rsplit("/", 1)[-1])
                for s in students_store:
                    if s["id"] == sid:
                        s["status"] = "INACTIVE"
                        return _FakeResponse(200, {"message": "Student deactivated successfully"})
                return _FakeResponse(404, {"detail": "Student not found"})
            return _FakeResponse(404, {"detail": "unexpected"})

        return handler

    def test_01_02_student_list_search_and_pagination_without_parent_phone(self) -> None:
        self._sign_in_admin()
        store = [
            {
                "id": i,
                "roll_number": f"R-{i:03d}",
                "name": f"Student {i}",
                "class_id": 1,
                "section_id": 10,
                "parent_phone": "9999999999",
                "status": "ACTIVE",
            }
            for i in range(1, 13)
        ]
        api = StudentsAPI(base_url="http://test/api/v1", transport=_CallbackTransport(self._base_handler(store)))
        page = StudentsPage(students_api=api)
        try:
            page.on_page_entered()
            self.assertTrue(_pump_events_until(lambda: page.table.rowCount() == 10))
            self.assertEqual(page.table.columnCount(), 6)
            headers = [page.table.horizontalHeaderItem(i).text() for i in range(6)]
            self.assertNotIn("Parent Phone", headers)
            self.assertEqual(page.table.item(0, 3).text(), "Class 10")
            self.assertEqual(page.table.item(0, 4).text(), "A")

            # Pagination -> Next page
            page._on_next_page()
            self.assertTrue(_pump_events_until(lambda: page.table.rowCount() == 2 and page._current_page == 2))

            # Search resets to page 1
            page.search_input.setText("R-011")
            page._on_search_clicked()
            self.assertTrue(_pump_events_until(lambda: page.table.rowCount() == 1 and page._current_page == 1))
            self.assertEqual(page.table.item(0, 1).text(), "R-011")
        finally:
            page.close()

    def test_03_04_add_dialog_class_section_dependency_and_validation(self) -> None:
        classes = [{"id": 1, "name": "Class 10"}, {"id": 2, "name": "Class 11"}]
        sections = [
            {"id": 10, "class_id": 1, "name": "A"},
            {"id": 20, "class_id": 2, "name": "Science"},
        ]
        dlg = StudentFormDialog(classes=classes, sections=sections)
        try:
            # Initial class 1 -> section A
            self.assertEqual(dlg.section_combo.currentData(), 10)
            # Switching class to 2 updates section dropdown to Science
            dlg.class_combo.setCurrentIndex(1)
            self.assertEqual(dlg.section_combo.currentData(), 20)

            # Empty name/roll validation
            self.assertIsNone(dlg.validate_and_build_payload())
            self.assertFalse(dlg.error_label.isHidden())
            self.assertEqual(dlg.error_label.text(), "Student name is required.")
            dlg.name_input.setText("Test Student")
            self.assertIsNone(dlg.validate_and_build_payload())
            dlg.roll_number_input.setText("R-100")
            payload = dlg.validate_and_build_payload()
            self.assertIsNotNone(payload)
            self.assertEqual(payload["class_id"], 2)
            self.assertEqual(payload["section_id"], 20)
        finally:
            dlg.close()

    def test_05_06_07_08_create_duplicate_update_and_deactivate_student(self) -> None:
        self._sign_in_admin()
        store = [
            {"id": 1, "roll_number": "R-001", "name": "Alice", "class_id": 1, "section_id": 10, "status": "ACTIVE"}
        ]
        api = StudentsAPI(base_url="http://test/api/v1", transport=_CallbackTransport(self._base_handler(store)))
        page = StudentsPage(students_api=api)
        try:
            page.on_page_entered()
            self.assertTrue(_pump_events_until(lambda: page.table.rowCount() == 1))

            # 5. Create student
            page.submit_create_student(
                {
                    "name": "Bob",
                    "roll_number": "R-002",
                    "class_id": 1,
                    "section_id": 11,
                    "parent_name": None,
                    "parent_phone": None,
                }
            )
            self.assertTrue(_pump_events_until(lambda: page.table.rowCount() == 2))

            # 6. Duplicate roll number -> 409 error displayed
            page.submit_create_student(
                {
                    "name": "Dup",
                    "roll_number": "R-002",
                    "class_id": 1,
                    "section_id": 10,
                    "parent_name": None,
                    "parent_phone": None,
                }
            )
            self.assertTrue(_pump_events_until(lambda: "already exists" in page.status_label.text().lower()))

            # 7. Update student (and verify edit dialog prepopulation)
            edit_dlg = StudentFormDialog(
                classes=page._classes, sections=page._sections, student=store[1]
            )
            self.assertEqual(edit_dlg.name_input.text(), "Bob")
            self.assertEqual(edit_dlg.roll_number_input.text(), "R-002")
            edit_dlg.close()

            page.submit_update_student(
                2,
                {
                    "name": "Bob Updated",
                    "roll_number": "R-002",
                    "class_id": 2,
                    "section_id": 20,
                    "parent_name": None,
                    "parent_phone": None,
                },
            )
            self.assertTrue(
                _pump_events_until(
                    lambda: page.table.item(1, 2) is not None and page.table.item(1, 2).text() == "Bob Updated"
                )
            )

            # 8. Deactivate confirmation: decline keeps ACTIVE; accept marks INACTIVE
            page.table.selectRow(1)
            page._confirm_deactivate = lambda _st: False
            page._on_deactivate_clicked()
            self.assertEqual(store[1]["status"], "ACTIVE")

            page._confirm_deactivate = lambda _st: True
            page._on_deactivate_clicked()
            self.assertTrue(_pump_events_until(lambda: store[1]["status"] == "INACTIVE"))
        finally:
            page.close()

    def test_09_10_human_auth_required_and_401_clears_session(self) -> None:
        # Unauthenticated -> buttons disabled, load_students_and_metadata returns False
        transport = _CallbackTransport(lambda *a: _FakeResponse(401, {"detail": "Token expired"}))
        api = StudentsAPI(base_url="http://test/api/v1", transport=transport)
        page = StudentsPage(students_api=api)
        try:
            self.assertFalse(page.add_btn.isEnabled())
            self.assertFalse(page.load_students_and_metadata())
            self.assertEqual(transport.calls, [])

            # Authenticated then 401 -> Session cleared and buttons disabled
            self._sign_in_admin()
            page.load_students_and_metadata()
            self.assertTrue(
                _pump_events_until(
                    lambda: not Session.is_authenticated()
                    and "Authentication required" in page.status_label.text()
                )
            )
            self.assertFalse(page.add_btn.isEnabled())
            self.assertIn("Authentication required", page.status_label.text())
        finally:
            page.close()

    def test_11_12_main_window_navigation_and_kiosk_startup_without_human_login(self) -> None:
        win = MainWindow(enable_periodic_sync=False)
        try:
            self.assertFalse(Session.is_authenticated())
            self.assertIn("students", win._nav_buttons)
            win.navigate_to("students")
            self.assertEqual(win.stack.currentWidget(), win.students_page)
            self.assertFalse(win.students_page.add_btn.isEnabled())
            win.navigate_to("dashboard")
            self.assertEqual(win.stack.currentWidget(), win.dashboard_page)
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
