import logging
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from cryptography.exceptions import InvalidTag

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.student_metadata_sync_service import (  # noqa: E402
    StudentMetadataSyncService,
    StudentSnapshotPaginationError,
    StudentSyncAuthenticationError,
    StudentSyncInstituteMismatchError,
    StudentSyncInvalidResponseError,
    StudentSyncNetworkError,
)


class MockCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._store[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._store.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        key = self.get_db_key(institute_slug, device_identifier)
        if key is None:
            raw = os.urandom(32)
            self._store[_account_key(institute_slug, device_identifier, "db_key")] = raw.hex()
            return raw
        return key

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        val = self._store.get(_account_key(institute_slug, device_identifier, "db_key"))
        return bytes.fromhex(val) if val is not None else None

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class MockResponse:
    def __init__(self, status_code: int, json_data: Any = None) -> None:
        self.status_code = status_code
        self._json_data = json_data

    def json(self) -> Any:
        return self._json_data


class ScriptedTransport:
    def __init__(self, handler: Callable[[dict[str, Any]], Any]) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Any:
        call = {"method": method, "url": url, "params": params, "json": json, "headers": headers}
        self.calls.append(call)
        res = self._handler(call)
        if isinstance(res, Exception):
            raise res
        return res


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class TestPhaseE52d43StudentMetadataSync(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "meta_sync_test.db"
        self.cred_store = MockCredentialStore()
        key = self.cred_store.get_or_create_db_key("lpu", "cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=key)
        self.local_db.initialize()
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.cred_store.set_device_secret("lpu", "cam-01", "secret-123")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _token_resp(self, token: str = "jwt-1") -> MockResponse:
        return MockResponse(
            200,
            {
                "access_token": token,
                "token_type": "bearer",
                "expires_in": 900,
                "device_id": 15,
                "institute_id": 1,
            },
        )

    def _make_service(self, handler: Callable[[dict[str, Any]], Any], *, page_limit: int = 2):
        transport = ScriptedTransport(handler)
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        svc = StudentMetadataSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
            page_limit=page_limit,
        )
        return transport, svc

    def test_01_encryption_nonce_uniqueness_and_tamper_rejection(self):
        meta = {
            "student_name": "Aarav Sharma",
            "roll_number": "R-001",
            "class_name": "Class 10",
            "section_name": "A",
            "student_status": "ACTIVE",
        }
        blob1 = self.local_db.encrypt_student_metadata(101, meta)
        blob2 = self.local_db.encrypt_student_metadata(101, meta)
        self.assertNotEqual(blob1[:12], blob2[:12])
        self.assertNotEqual(blob1, blob2)
        self.assertNotIn(b"Aarav", blob1)
        self.assertNotIn(b"R-001", blob1)

        dec = self.local_db.decrypt_student_metadata(101, blob1)
        self.assertEqual(dec["student_name"], "Aarav Sharma")
        self.assertEqual(dec["roll_number"], "R-001")

        # Tampered ciphertext or wrong student_id AAD must fail
        tampered = bytearray(blob1)
        tampered[-1] ^= 0xFF
        with self.assertRaises(InvalidTag):
            self.local_db.decrypt_student_metadata(101, bytes(tampered))
        with self.assertRaises(InvalidTag):
            self.local_db.decrypt_student_metadata(102, blob1)

        # Missing metadata returns None
        self.assertIsNone(self.local_db.get_student_metadata(999))

    def test_02_multipage_snapshot_staging_atomic_commit_and_no_pii_in_sqlite_or_logs(self):
        handler_log = _ListLogHandler()
        meta_logger = logging.getLogger("services.student_metadata_sync_service")
        meta_logger.setLevel(logging.INFO)
        meta_logger.addHandler(handler_log)
        try:
            def handler(call: dict[str, Any]):
                url = call["url"]
                if url.endswith("/device/auth/token"):
                    return self._token_resp()
                if url.endswith("/device/students/snapshot"):
                    after_id = call["params"]["after_student_id"]
                    if after_id == 0:
                        return MockResponse(
                            200,
                            {
                                "institute_id": 1,
                                "snapshot_cursor": 20,
                                "items": [
                                    {
                                        "student_id": 1,
                                        "student_name": "Aarav Sharma",
                                        "roll_number": "ROLL-101",
                                        "class_name": "Class 10",
                                        "section_name": "A",
                                        "student_status": "ACTIVE",
                                    },
                                    {
                                        "student_id": 2,
                                        "student_name": "Meera Nair",
                                        "roll_number": "ROLL-102",
                                        "class_name": "Class 10",
                                        "section_name": "A",
                                        "student_status": "ACTIVE",
                                    },
                                ],
                                "next_after_student_id": 2,
                                "has_more": True,
                            },
                        )
                    # During page 2, active table must still be empty
                    self.assertEqual(self.local_db.get_all_active_student_metadata(), [])
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "snapshot_cursor": 20,
                            "items": [
                                {
                                    "student_id": 3,
                                    "student_name": "Kabir Verma",
                                    "roll_number": "ROLL-103",
                                    "class_name": "Class 11",
                                    "section_name": "B",
                                    "student_status": "ACTIVE",
                                }
                            ],
                            "next_after_student_id": None,
                            "has_more": False,
                        },
                    )
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "next_cursor": 20,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )

            _, svc = self._make_service(handler, page_limit=2)
            res = svc.sync_full_snapshot()
            self.assertEqual(res["staged_count"], 3)
            self.assertEqual(res["last_cursor"], 20)

            all_meta = self.local_db.get_all_active_student_metadata()
            self.assertEqual([m["student_id"] for m in all_meta], [1, 2, 3])
            self.assertEqual(self.local_db.get_student_metadata(2)["student_name"], "Meera Nair")

            # Verify no plaintext PII in SQLite or logs
            conn = sqlite3.connect(self.db_path)
            try:
                raw_rows = conn.execute("SELECT student_id, encrypted_metadata FROM student_metadata").fetchall()
            finally:
                conn.close()
            raw_dump = repr(raw_rows)
            all_logs = "\n".join(handler_log.messages)
            for pii in ("Aarav", "Meera", "Kabir", "ROLL-101", "ROLL-102", "ROLL-103"):
                self.assertNotIn(pii, raw_dump)
                self.assertNotIn(pii, all_logs)
        finally:
            meta_logger.removeHandler(handler_log)

    def test_03_interrupted_snapshot_and_cursor_mismatch(self):
        # Seed active metadata + interrupted staging
        self.local_db.apply_student_changes_atomically(
            [
                {
                    "change_id": 5,
                    "change_type": "UPSERT",
                    "student_id": 10,
                    "student_name": "Existing Student",
                    "roll_number": "EX-10",
                    "class_name": "Class 9",
                    "section_name": "A",
                    "student_status": "ACTIVE",
                }
            ],
            next_cursor=5,
        )
        self.local_db.upsert_student_metadata_staging(
            student_id=999,
            student_name="Stale Staging",
            roll_number="ST-999",
            class_name="Class 1",
            section_name="Z",
        )
        self.local_db.update_student_sync_state(
            5, snapshot_in_progress=True, snapshot_cursor=8, after_student_id=50
        )

        # Snapshot cursor mismatch across pages must fail without touching active metadata
        def bad_cursor_handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_resp()
            if call["params"]["after_student_id"] == 0:
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "snapshot_cursor": 10,
                        "items": [
                            {
                                "student_id": 1,
                                "student_name": "One",
                                "roll_number": "1",
                                "class_name": "C1",
                                "section_name": "A",
                                "student_status": "ACTIVE",
                            }
                        ],
                        "next_after_student_id": 1,
                        "has_more": True,
                    },
                )
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "snapshot_cursor": 11,  # changed!
                    "items": [],
                    "next_after_student_id": None,
                    "has_more": False,
                },
            )

        _, svc = self._make_service(bad_cursor_handler)
        with self.assertRaises(StudentSnapshotPaginationError):
            svc.sync_full_snapshot()

        # Existing student 10 preserved, stale 999 not committed
        self.assertEqual([m["student_id"] for m in self.local_db.get_all_active_student_metadata()], [10])
        self.assertEqual(self.local_db.get_student_sync_state()["last_cursor"], 5)

    def test_04_incremental_upsert_delete_monotonicity_ordering_and_resync(self):
        self.local_db.update_student_sync_state(10)

        # Backwards cursor & invalid ordering rejected at LocalDatabase layer
        with self.assertRaises(ValueError):
            self.local_db.apply_student_changes_atomically([], next_cursor=9)
        with self.assertRaises(ValueError):
            self.local_db.apply_student_changes_atomically(
                [
                    {"change_id": 12, "change_type": "DELETE", "student_id": 1},
                    {"change_id": 11, "change_type": "DELETE", "student_id": 2},
                ],
                next_cursor=12,
            )
        self.assertEqual(self.local_db.get_student_sync_state()["last_cursor"], 10)

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_resp()
            if call["url"].endswith("/device/students/changes"):
                cursor = call["params"]["cursor"]
                if cursor == 10:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "next_cursor": 12,
                            "has_more": False,
                            "resync_required": False,
                            "watermark": 0,
                            "changes": [
                                {
                                    "change_id": 11,
                                    "change_type": "UPSERT",
                                    "student_id": 50,
                                    "student_name": "Riya Sen",
                                    "roll_number": "R-50",
                                    "class_name": "Class 12",
                                    "section_name": "A",
                                    "student_status": "ACTIVE",
                                },
                                {
                                    "change_id": 12,
                                    "change_type": "UPSERT",
                                    "student_id": 51,
                                    "student_name": "Dev Patel",
                                    "roll_number": "R-51",
                                    "class_name": "Class 12",
                                    "section_name": "B",
                                    "student_status": "ACTIVE",
                                },
                            ],
                        },
                    )
                if cursor == 12:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "next_cursor": 12,
                            "has_more": False,
                            "resync_required": True,
                            "watermark": 20,
                            "changes": [],
                        },
                    )
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "next_cursor": 25,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 20,
                        "changes": [],
                    },
                )
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "snapshot_cursor": 25,
                    "items": [
                        {
                            "student_id": 50,
                            "student_name": "Riya Sen",
                            "roll_number": "R-50",
                            "class_name": "Class 12",
                            "section_name": "A",
                            "student_status": "ACTIVE",
                        }
                    ],
                    "next_after_student_id": None,
                    "has_more": False,
                },
            )

        _, svc = self._make_service(handler)
        r1 = svc.sync_incremental()
        self.assertEqual(r1["changes_applied"], 2)
        self.assertEqual(r1["last_cursor"], 12)

        # Delete student 51 locally via apply_student_changes_atomically? Let's test resync_required next
        r2 = svc.sync()
        self.assertEqual(r2["mode"], "full_snapshot")
        self.assertEqual(r2["last_cursor"], 25)
        self.assertIsNone(self.local_db.get_student_metadata(51))
        self.assertIsNotNone(self.local_db.get_student_metadata(50))

    def test_05_institute_mismatch_401_retry_403_halt_and_network_preserves_queue(self):
        event_id = self.local_db.enqueue_attendance(
            student_id=50,
            device_event_time_utc="2026-12-11T10:00:00+00:00",
        )
        self.local_db.apply_student_changes_atomically(
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 50,
                    "student_name": "Cached Student",
                    "roll_number": "C-50",
                    "class_name": "Class 10",
                    "section_name": "A",
                    "student_status": "ACTIVE",
                }
            ],
            next_cursor=1,
        )

        # Institute mismatch
        _, svc_mismatch = self._make_service(
            lambda c: self._token_resp()
            if c["url"].endswith("/device/auth/token")
            else MockResponse(
                200,
                {
                    "institute_id": 999,
                    "next_cursor": 1,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )
        )
        with self.assertRaises(StudentSyncInstituteMismatchError):
            svc_mismatch.sync_incremental()

        # HTTP 401 refreshes token once
        tok_n = {"n": 0}

        def handler_401(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                tok_n["n"] += 1
                return self._token_resp(f"jwt-{tok_n['n']}")
            if call["headers"]["Authorization"] == "Bearer jwt-1":
                return MockResponse(401, {"detail": "Expired"})
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "next_cursor": 1,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        _, svc_401 = self._make_service(handler_401)
        svc_401.sync_incremental()
        self.assertEqual(tok_n["n"], 2)

        # Network error preserves cached metadata and attendance queue
        _, svc_net = self._make_service(
            lambda c: self._token_resp()
            if c["url"].endswith("/device/auth/token")
            else requests.ConnectionError("Offline")
        )
        with self.assertRaises(StudentSyncNetworkError):
            svc_net.sync_incremental()
        self.assertIsNotNone(self.local_db.get_student_metadata(50))
        self.assertEqual([r["client_event_id"] for r in self.local_db.get_pending_attendance()], [event_id])

        # HTTP 403 halts and updates device status while preserving queue
        _, svc_403 = self._make_service(
            lambda c: self._token_resp()
            if c["url"].endswith("/device/auth/token")
            else MockResponse(403, {"detail": "Device has been suspended"})
        )
        with self.assertRaises(StudentSyncAuthenticationError):
            svc_403.sync_incremental()
        self.assertEqual(self.local_db.load_device_config()["device_status"], "SUSPENDED")
        self.assertEqual([r["client_event_id"] for r in self.local_db.get_pending_attendance()], [event_id])


if __name__ == "__main__":
    unittest.main()
