import logging
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_ROOT) not in sys.path:
    sys.path.insert(0, str(DESKTOP_ROOT))

from core.session import Session  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import (  # noqa: E402
    DeviceAccessDeniedError,
    DeviceAuthService,
    DeviceConfigMissingError,
    DeviceInvalidCredentialsError,
    DeviceNetworkError,
    DeviceSecretMissingError,
)
from services.device_enrollment_service import (  # noqa: E402
    DeviceEnrollmentConflictError,
    DeviceEnrollmentNetworkError,
    DeviceEnrollmentRejectedError,
    DeviceEnrollmentResponseError,
    DeviceEnrollmentService,
)
from services.local_db import LocalDatabase  # noqa: E402


class MockCredentialStore(CredentialStore):
    """In-memory CredentialStore for isolated unit tests."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_device_secret(
        self, institute_slug: str, device_identifier: str, secret: str
    ) -> None:
        if not secret or not secret.strip():
            raise ValueError("device_secret must not be empty")
        self._store[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[str]:
        return self._store.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> bytes:
        key = self.get_db_key(institute_slug, device_identifier)
        if key is None:
            raw = os.urandom(32)
            self._store[_account_key(institute_slug, device_identifier, "db_key")] = raw.hex()
            return raw
        return key

    def get_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[bytes]:
        val = self._store.get(_account_key(institute_slug, device_identifier, "db_key"))
        return bytes.fromhex(val) if val is not None else None

    def delete_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class MockResponse:
    def __init__(self, status_code: int, json_data: Any = None, raw_error: Optional[Exception] = None):
        self.status_code = status_code
        self._json_data = json_data
        self._raw_error = raw_error

    def json(self) -> Any:
        if self._raw_error is not None:
            raise self._raw_error
        return self._json_data


class MockHttpTransport:
    def __init__(self, handlers: list[Any]) -> None:
        self._handlers = list(handlers)
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Any:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "json": json,
                "headers": headers,
                "timeout": timeout,
            }
        )
        if not self._handlers:
            raise AssertionError("No mock HTTP response left for call")
        next_item = self._handlers.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class TestPhaseE52b2bDeviceEnrollmentAndAuth(unittest.TestCase):
    def setUp(self):
        Session.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "device_test.db"
        self.cred_store = MockCredentialStore()
        db_key = self.cred_store.get_or_create_db_key("lpu", "gate-cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=db_key)
        self.local_db.initialize()
        self.clock = FakeClock(1000.0)

    def tearDown(self):
        Session.clear()
        self.tmpdir.cleanup()

    def _seed_enrolled_device(self, status: str = "ACTIVE") -> None:
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="gate-cam-01",
            device_name="Main Gate Camera",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status=status,
            last_sync_at="2026-12-10T09:00:00+00:00",
        )

    def _dump_sqlite_text(self) -> str:
        conn = sqlite3.connect(self.db_path)
        try:
            parts: list[str] = []
            for table in ("device_config", "sync_state", "attendance_queue"):
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                parts.append(repr(rows))
            return "\n".join(parts)
        finally:
            conn.close()

    def test_01_successful_device_enrollment_and_02_config_persistence(self):
        transport = MockHttpTransport(
            [
                MockResponse(
                    201,
                    {
                        "id": 15,
                        "institute_id": 1,
                        "device_identifier": "gate-cam-01",
                        "device_name": "Main Gate Camera",
                        "status": "PENDING",
                    },
                )
            ]
        )
        svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )

        result = svc.enroll(
            institute_slug="lpu",
            enrollment_code="ENROLL-SECRET-CODE-999",
            device_identifier="gate-cam-01",
            device_name="Main Gate Camera",
        )

        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], "https://api.example.com/api/v1/devices/enroll")
        self.assertEqual(
            call["json"],
            {
                "enrollment_code": "ENROLL-SECRET-CODE-999",
                "device_identifier": "gate-cam-01",
                "device_name": "Main Gate Camera",
            },
        )

        self.assertEqual(result["device_status"], "PENDING")
        self.assertEqual(result["model_version"], "dlib-128d")

        cfg = self.local_db.load_device_config()
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["institute_slug"], "lpu")
        self.assertEqual(cfg["device_id"], 15)
        self.assertEqual(cfg["institute_id"], 1)
        self.assertEqual(cfg["device_identifier"], "gate-cam-01")
        self.assertEqual(cfg["device_name"], "Main Gate Camera")
        self.assertEqual(cfg["device_status"], "PENDING")
        self.assertEqual(cfg["model_version"], "dlib-128d")

        # Enrollment code must not be persisted anywhere in SQLite
        self.assertNotIn("ENROLL-SECRET-CODE-999", self._dump_sqlite_text())

    def test_03_enrollment_response_does_not_require_device_secret(self):
        transport = MockHttpTransport(
            [
                MockResponse(
                    201,
                    {
                        "id": 22,
                        "institute_id": 2,
                        "device_identifier": "lab-cam-02",
                        "device_name": "Lab Camera",
                        "status": "PENDING",
                    },
                )
            ]
        )
        svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
        )
        result = svc.enroll(
            institute_slug="abc-inst",
            enrollment_code="CODE-123",
            device_identifier="lab-cam-02",
            device_name="Lab Camera",
        )
        self.assertNotIn("device_secret", result)
        self.assertIsNone(self.cred_store.get_device_secret("abc-inst", "lab-cam-02"))

    def test_04_invalid_enrollment_response_rejected(self):
        transport = MockHttpTransport(
            [
                MockResponse(
                    201,
                    {
                        "id": "not-an-int",
                        "institute_id": 1,
                        "device_identifier": "gate-cam-01",
                        "device_name": "Main Gate Camera",
                        "status": "PENDING",
                    },
                )
            ]
        )
        svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
        )
        with self.assertRaises(DeviceEnrollmentResponseError):
            svc.enroll(
                institute_slug="lpu",
                enrollment_code="CODE-123",
                device_identifier="gate-cam-01",
                device_name="Main Gate Camera",
            )
        self.assertIsNone(self.local_db.load_device_config())

    def test_05_duplicate_enrollment_and_api_errors(self):
        transport = MockHttpTransport(
            [
                MockResponse(409, {"detail": "Device identifier already registered in this institute"}),
                MockResponse(404, {"detail": "Invalid enrollment code"}),
                requests.ConnectionError("DNS resolution failed"),
            ]
        )
        svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
        )
        with self.assertRaises(DeviceEnrollmentConflictError):
            svc.enroll(
                institute_slug="lpu",
                enrollment_code="CODE-1",
                device_identifier="gate-cam-01",
                device_name="Main Gate",
            )
        with self.assertRaises(DeviceEnrollmentRejectedError):
            svc.enroll(
                institute_slug="lpu",
                enrollment_code="BAD-CODE",
                device_identifier="gate-cam-01",
                device_name="Main Gate",
            )
        with self.assertRaises(DeviceEnrollmentNetworkError):
            svc.enroll(
                institute_slug="lpu",
                enrollment_code="CODE-2",
                device_identifier="gate-cam-01",
                device_name="Main Gate",
            )

    def test_06_secure_device_secret_provisioning(self):
        svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=MockHttpTransport([]),
        )
        secret_value = "devsec_super_secret_token_value_12345"
        ret = svc.store_provisioned_secret(
            institute_slug="lpu",
            device_identifier="gate-cam-01",
            device_secret=secret_value,
        )
        self.assertIsNone(ret)
        self.assertEqual(
            self.cred_store.get_device_secret("lpu", "gate-cam-01"),
            secret_value,
        )
        self.assertIn("lpu:gate-cam-01:device_secret", self.cred_store._store)
        self.assertNotIn(secret_value, self._dump_sqlite_text())

    def test_07_missing_device_configuration_raises(self):
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=MockHttpTransport([]),
            clock=self.clock,
        )
        with self.assertRaises(DeviceConfigMissingError):
            auth.get_valid_token()

    def test_08_missing_device_secret_raises(self):
        self._seed_enrolled_device()
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=MockHttpTransport([]),
            clock=self.clock,
        )
        with self.assertRaises(DeviceSecretMissingError):
            auth.get_valid_token()

    def test_09_successful_token_exchange_and_10_jwt_memory_only(self):
        self._seed_enrolled_device()
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        jwt_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.device.payload"
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": jwt_token,
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                )
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
            clock=self.clock,
        )

        token = auth.get_valid_token()
        self.assertEqual(token, jwt_token)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], "https://api.example.com/api/v1/device/auth/token")
        self.assertEqual(
            transport.calls[0]["json"],
            {
                "institute_slug": "lpu",
                "device_identifier": "gate-cam-01",
                "device_secret": "secret-abc",
            },
        )
        # JWT must not appear in SQLite or CredentialStore
        self.assertNotIn(jwt_token, self._dump_sqlite_text())
        self.assertNotIn(jwt_token, repr(self.cred_store._store))

    def test_11_token_reuse_before_expiry_and_12_refresh_within_60s(self):
        self._seed_enrolled_device()
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": "jwt-token-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                ),
                MockResponse(
                    200,
                    {
                        "access_token": "jwt-token-2",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                ),
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
            clock=self.clock,
        )

        self.assertEqual(auth.get_valid_token(), "jwt-token-1")
        self.clock.advance(800.0)  # 100s remaining (> 60s window) -> reuse
        self.assertEqual(auth.get_valid_token(), "jwt-token-1")
        self.assertEqual(len(transport.calls), 1)

        self.clock.advance(45.0)  # 55s remaining (<= 60s window) -> refresh
        self.assertEqual(auth.get_valid_token(), "jwt-token-2")
        self.assertEqual(len(transport.calls), 2)

    def test_13_successful_device_me_verification(self):
        self._seed_enrolled_device(status="PENDING")
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": "jwt-token-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                ),
                MockResponse(
                    200,
                    {
                        "device_id": 15,
                        "institute_id": 1,
                        "device_identifier": "gate-cam-01",
                        "device_name": "Main Gate Camera",
                        "status": "ACTIVE",
                        "credential_version": 2,
                    },
                ),
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
            clock=self.clock,
        )

        me = auth.verify_device_session()
        self.assertEqual(me["status"], "ACTIVE")
        self.assertEqual(me["credential_version"], 2)
        self.assertEqual(
            transport.calls[1]["headers"],
            {"Authorization": "Bearer jwt-token-1"},
        )

        cfg = self.local_db.load_device_config()
        self.assertEqual(cfg["device_status"], "ACTIVE")
        self.assertEqual(cfg["last_sync_at"], "2026-12-10T09:00:00+00:00")
        self.assertEqual(cfg["device_name"], "Main Gate Camera")

    def test_14_401_clears_in_memory_jwt_and_preserves_secret_and_queue(self):
        self._seed_enrolled_device(status="ACTIVE")
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        event_id = self.local_db.enqueue_attendance(
            student_id=101,
            device_event_time_utc="2026-12-11T06:00:00+00:00",
            confidence_score=0.92,
        )
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": "jwt-token-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                ),
                MockResponse(401, {"detail": "Invalid device token"}),
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
            clock=self.clock,
        )

        with self.assertRaises(DeviceInvalidCredentialsError):
            auth.verify_device_session()

        self.assertIsNone(auth._access_token)
        self.assertEqual(self.cred_store.get_device_secret("lpu", "gate-cam-01"), "secret-abc")
        pending = self.local_db.get_pending_attendance()
        self.assertEqual([row["client_event_id"] for row in pending], [event_id])

    def test_15_403_updates_device_status_and_preserves_queue(self):
        self._seed_enrolled_device(status="ACTIVE")
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        event_id = self.local_db.enqueue_attendance(
            student_id=102,
            device_event_time_utc="2026-12-11T06:05:00+00:00",
            confidence_score=0.95,
        )
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": "jwt-token-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                ),
                MockResponse(403, {"detail": "Device has been revoked"}),
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
            clock=self.clock,
        )

        with self.assertRaises(DeviceAccessDeniedError):
            auth.verify_device_session()

        self.assertIsNone(auth._access_token)
        self.assertEqual(self.local_db.load_device_config()["device_status"], "REVOKED")
        self.assertEqual(self.cred_store.get_device_secret("lpu", "gate-cam-01"), "secret-abc")
        pending = self.local_db.get_pending_attendance()
        self.assertEqual([row["client_event_id"] for row in pending], [event_id])

    def test_16_network_failure_preserves_credentials_and_queue(self):
        self._seed_enrolled_device(status="ACTIVE")
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        event_id = self.local_db.enqueue_attendance(
            student_id=103,
            device_event_time_utc="2026-12-11T06:10:00+00:00",
        )
        transport = MockHttpTransport([requests.Timeout("Connection timed out")])
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
            clock=self.clock,
        )

        with self.assertRaises(DeviceNetworkError):
            auth.get_valid_token()

        self.assertEqual(self.local_db.load_device_config()["device_status"], "ACTIVE")
        self.assertEqual(self.cred_store.get_device_secret("lpu", "gate-cam-01"), "secret-abc")
        pending = self.local_db.get_pending_attendance()
        self.assertEqual([row["client_event_id"] for row in pending], [event_id])

    def test_17_human_session_remains_independent(self):
        Session.set("human-admin-jwt", {"id": 1, "role": "INSTITUTE_ADMIN"})
        self._seed_enrolled_device(status="ACTIVE")
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "secret-abc")
        transport = MockHttpTransport(
            [
                MockResponse(
                    200,
                    {
                        "access_token": "device-jwt-only",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                )
            ]
        )
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            transport=transport,
            clock=self.clock,
        )

        device_token = auth.get_valid_token()
        self.assertEqual(device_token, "device-jwt-only")
        self.assertEqual(Session.token, "human-admin-jwt")

        auth.clear_token()
        self.assertEqual(Session.token, "human-admin-jwt")

        Session.clear()
        self.assertFalse(Session.is_authenticated())

    def test_18_no_secrets_or_jwts_in_sqlite_or_logs(self):
        handler = _ListLogHandler()
        enroll_logger = logging.getLogger("services.device_enrollment_service")
        auth_logger = logging.getLogger("services.device_auth_service")
        enroll_logger.setLevel(logging.INFO)
        auth_logger.setLevel(logging.INFO)
        enroll_logger.addHandler(handler)
        auth_logger.addHandler(handler)
        try:
            transport = MockHttpTransport(
                [
                    MockResponse(
                        201,
                        {
                            "id": 15,
                            "institute_id": 1,
                            "device_identifier": "gate-cam-01",
                            "device_name": "Main Gate Camera",
                            "status": "PENDING",
                        },
                    ),
                    MockResponse(
                        200,
                        {
                            "access_token": "super-secret-device-jwt-xyz",
                            "token_type": "bearer",
                            "expires_in": 900,
                            "device_id": 15,
                            "institute_id": 1,
                        },
                    ),
                ]
            )
            enroll_svc = DeviceEnrollmentService(
                local_db=self.local_db,
                credential_store=self.cred_store,
                transport=transport,
            )
            enroll_svc.enroll(
                institute_slug="lpu",
                enrollment_code="ENROLL-CODE-SECRET-777",
                device_identifier="gate-cam-01",
                device_name="Main Gate Camera",
            )
            enroll_svc.store_provisioned_secret(
                institute_slug="lpu",
                device_identifier="gate-cam-01",
                device_secret="DEVICE-SECRET-VALUE-888",
            )

            auth_svc = DeviceAuthService(
                local_db=self.local_db,
                credential_store=self.cred_store,
                transport=transport,
                clock=self.clock,
            )
            auth_svc.get_valid_token()

            all_logs = "\n".join(handler.messages)
            sqlite_dump = self._dump_sqlite_text()
            for sensitive in (
                "ENROLL-CODE-SECRET-777",
                "DEVICE-SECRET-VALUE-888",
                "super-secret-device-jwt-xyz",
            ):
                self.assertNotIn(sensitive, all_logs)
                self.assertNotIn(sensitive, sqlite_dump)
        finally:
            enroll_logger.removeHandler(handler)
            auth_logger.removeHandler(handler)


if __name__ == "__main__":
    unittest.main()
