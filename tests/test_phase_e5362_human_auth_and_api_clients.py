import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Union

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import requests
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from api.auth_api import AuthAPI, AuthNetworkError, AuthUnauthorizedError
from api.students_api import (
    HumanAuthRequiredError,
    HumanConflictError,
    HumanForbiddenError,
    HumanNetworkError,
    HumanNotFoundError,
    HumanValidationError,
    StudentsAPI,
)
from controllers.login_controller import LoginController
from core.session import Session
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.local_db import LocalDatabase
from ui.login_window import AdminLoginDialog
from ui.main_window import MainWindow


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


class HumanAuthAndApiClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        Session.clear()

    def tearDown(self) -> None:
        Session.clear()

    def test_01_successful_human_login_populates_session(self) -> None:
        def handler(method, url, json_body, headers, params):
            if url.endswith("/auth/login"):
                self.assertEqual(json_body, {"email": "admin@inst.edu", "password": "secret"})
                return _FakeResponse(
                    200,
                    {
                        "access_token": "human-jwt-1",
                        "token_type": "bearer",
                        "scope": "tenant",
                        "institute_id": 1,
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            if url.endswith("/me"):
                self.assertEqual(headers["Authorization"], "Bearer human-jwt-1")
                return _FakeResponse(
                    200,
                    {
                        "id": 5,
                        "name": "Admin User",
                        "email": "admin@inst.edu",
                        "scope": "tenant",
                        "is_platform_super_admin": False,
                        "institute_id": 1,
                        "institute_name": "LPU",
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        ctrl = LoginController(auth_api=AuthAPI(base_url="http://test/api/v1", transport=_CallbackTransport(handler)))
        res = ctrl.sign_in("  Admin@Inst.Edu ", "secret")
        self.assertEqual(res["status"], "authenticated")
        self.assertTrue(Session.is_authenticated())
        self.assertEqual(Session.token, "human-jwt-1")
        self.assertEqual(Session.user["institute_id"], 1)
        self.assertEqual(Session.user["role"], "INSTITUTE_ADMIN")

    def test_02_invalid_credentials_rejected_and_session_empty(self) -> None:
        def handler(method, url, json_body, headers, params):
            return _FakeResponse(401, {"detail": "Invalid credentials"})

        ctrl = LoginController(auth_api=AuthAPI(base_url="http://test/api/v1", transport=_CallbackTransport(handler)))
        with self.assertRaises(AuthUnauthorizedError):
            ctrl.sign_in("admin@inst.edu", "wrong")
        self.assertFalse(Session.is_authenticated())
        self.assertIsNone(Session.token)

    def test_03_04_institute_selection_required_and_completion(self) -> None:
        def handler(method, url, json_body, headers, params):
            if url.endswith("/auth/login"):
                return _FakeResponse(
                    200,
                    {
                        "requires_institute_selection": True,
                        "selection_token": "sel-jwt-1",
                        "token_type": "bearer",
                        "institutes": [
                            {"institute_id": 1, "name": "Inst A", "slug": "inst-a", "role": "TEACHER"},
                            {"institute_id": 2, "name": "Inst B", "slug": "inst-b", "role": "INSTITUTE_ADMIN"},
                        ],
                    },
                )
            if url.endswith("/auth/select-institute"):
                self.assertEqual(headers["Authorization"], "Bearer sel-jwt-1")
                self.assertEqual(json_body, {"institute_id": 2})
                return _FakeResponse(
                    200,
                    {
                        "access_token": "human-jwt-inst2",
                        "token_type": "bearer",
                        "scope": "tenant",
                        "institute_id": 2,
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            if url.endswith("/me"):
                self.assertEqual(headers["Authorization"], "Bearer human-jwt-inst2")
                return _FakeResponse(
                    200,
                    {
                        "id": 5,
                        "name": "Multi Admin",
                        "email": "multi@inst.edu",
                        "scope": "tenant",
                        "is_platform_super_admin": False,
                        "institute_id": 2,
                        "institute_name": "Inst B",
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        ctrl = LoginController(auth_api=AuthAPI(base_url="http://test/api/v1", transport=_CallbackTransport(handler)))
        step1 = ctrl.sign_in("multi@inst.edu", "secret")
        self.assertEqual(step1["status"], "select_institute")
        self.assertFalse(Session.is_authenticated())

        step2 = ctrl.select_institute(selection_token=step1["selection_token"], institute_id=2)
        self.assertEqual(step2["status"], "authenticated")
        self.assertEqual(Session.token, "human-jwt-inst2")
        self.assertEqual(Session.user["institute_id"], 2)

    def test_05_06_session_storage_clearing_and_human_bearer_headers(self) -> None:
        Session.set("human-jwt-abc", {"id": 1, "institute_id": 1, "role": "INSTITUTE_ADMIN"})
        transport = _CallbackTransport(
            lambda m, u, j, h, p: _FakeResponse(200, [] if u.endswith("/classes") or u.endswith("/sections") or "/students" in u else {"student_id": 1, "registered": False})
        )
        api = StudentsAPI(base_url="http://test/api/v1", transport=transport)
        api.list_classes()
        api.list_sections(class_id=3)
        api.list_students(search="alice", page=2, limit=25)
        api.get_face_status(1)

        self.assertEqual(len(transport.calls), 4)
        for call in transport.calls:
            self.assertEqual(call["headers"]["Authorization"], "Bearer human-jwt-abc")
        self.assertEqual(transport.calls[1]["params"], {"class_id": 3})
        self.assertEqual(transport.calls[2]["params"], {"page": 2, "limit": 25, "search": "alice"})

        Session.clear()
        self.assertFalse(Session.is_authenticated())
        with self.assertRaises(HumanAuthRequiredError):
            api.list_classes()

    def test_07_device_jwt_never_used_for_human_apis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = MockCredentialStore()
            db = LocalDatabase(
                db_path=Path(tmp) / "local.db",
                encryption_key=cred.get_or_create_db_key("_local_db", "encryption_key"),
            )
            db.initialize()
            db.save_device_config(
                institute_slug="inst-a",
                institute_id=1,
                device_id=10,
                device_identifier="kiosk-a",
                device_name="Kiosk A",
                timezone_name="Asia/Kolkata",
                model_version="dlib-128d",
                device_status="ACTIVE",
            )
            cred.set_device_secret("inst-a", "kiosk-a", "dev-secret")
            dev_transport = _CallbackTransport(
                lambda m, u, j, h, p: _FakeResponse(
                    200,
                    {
                        "access_token": "device-jwt-only",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            )
            dev_auth = DeviceAuthService(
                local_db=db, credential_store=cred, base_url="http://test/api/v1", transport=dev_transport
            )
            self.assertEqual(dev_auth.get_valid_token(), "device-jwt-only")

            # Human Session is empty -> StudentsAPI MUST NOT fall back to device JWT
            human_transport = _CallbackTransport(lambda *a: _FakeResponse(200, []))
            api = StudentsAPI(base_url="http://test/api/v1", transport=human_transport)
            with self.assertRaises(HumanAuthRequiredError):
                api.list_classes()
            self.assertEqual(human_transport.calls, [])

    def test_08_09_10_http_401_clears_session_403_404_409_422_and_network_errors(self) -> None:
        Session.set("human-jwt-exp", {"id": 1})
        api_401 = StudentsAPI(
            base_url="http://test/api/v1",
            transport=_CallbackTransport(lambda *a: _FakeResponse(401, {"detail": "Token expired"})),
        )
        with self.assertRaises(HumanAuthRequiredError):
            api_401.list_students()
        self.assertFalse(Session.is_authenticated())

        Session.set("human-jwt-ok", {"id": 1})
        for code, exc_cls in (
            (403, HumanForbiddenError),
            (404, HumanNotFoundError),
            (409, HumanConflictError),
            (422, HumanValidationError),
        ):
            api_err = StudentsAPI(
                base_url="http://test/api/v1",
                transport=_CallbackTransport(lambda *a, c=code: _FakeResponse(c, {"detail": f"err-{c}"})),
            )
            with self.assertRaises(exc_cls):
                api_err.list_classes()

        def net_fail(*_args):
            raise requests.ConnectionError("Connection refused")

        api_net = StudentsAPI(base_url="http://test/api/v1", transport=_CallbackTransport(net_fail))
        with self.assertRaises(HumanNetworkError):
            api_net.list_classes()

        auth_net = AuthAPI(base_url="http://test/api/v1", transport=_CallbackTransport(net_fail))
        with self.assertRaises(AuthNetworkError):
            auth_net.login_user(email="a@b.com", password="pw")

    def test_11_logout_preserves_device_credentials_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = MockCredentialStore()
            db = LocalDatabase(
                db_path=Path(tmp) / "local.db",
                encryption_key=cred.get_or_create_db_key("_local_db", "encryption_key"),
            )
            db.initialize()
            db.save_device_config(
                institute_slug="inst-a",
                institute_id=1,
                device_id=10,
                device_identifier="kiosk-a",
                device_name="Kiosk A",
                timezone_name="Asia/Kolkata",
                model_version="dlib-128d",
                device_status="ACTIVE",
            )
            cred.set_device_secret("inst-a", "kiosk-a", "dev-secret-keep")
            Session.set("human-jwt", {"id": 1})

            ctrl = LoginController(auth_api=AuthAPI(base_url="http://test/api/v1"))
            ctrl.logout()

            self.assertFalse(Session.is_authenticated())
            self.assertEqual(cred.get_device_secret("inst-a", "kiosk-a"), "dev-secret-keep")
            self.assertEqual(db.load_device_config()["device_identifier"], "kiosk-a")

    def test_12_kiosk_startup_without_human_login_and_admin_dialog_flow(self) -> None:
        win = MainWindow(enable_periodic_sync=False)
        try:
            self.assertFalse(Session.is_authenticated())
            self.assertEqual(win.windowTitle(), "Face Attendance System")
        finally:
            win.close()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/auth/login"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "human-dialog-jwt",
                        "token_type": "bearer",
                        "scope": "tenant",
                        "institute_id": 1,
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            if url.endswith("/me"):
                return _FakeResponse(
                    200,
                    {
                        "id": 9,
                        "name": "Dialog Admin",
                        "email": "admin@lpu.edu",
                        "scope": "tenant",
                        "is_platform_super_admin": False,
                        "institute_id": 1,
                        "institute_name": "LPU",
                        "role": "INSTITUTE_ADMIN",
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        ctrl = LoginController(auth_api=AuthAPI(base_url="http://test/api/v1", transport=_CallbackTransport(handler)))
        dlg = AdminLoginDialog(login_controller=ctrl)
        try:
            dlg.email_input.setText("admin@lpu.edu")
            dlg.password_input.setText("password123")
            dlg._on_sign_in_clicked()
            self.assertTrue(_pump_events_until(lambda: Session.is_authenticated()))
            self.assertEqual(Session.token, "human-dialog-jwt")
            dlg._on_sign_out_clicked()
            self.assertFalse(Session.is_authenticated())
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
