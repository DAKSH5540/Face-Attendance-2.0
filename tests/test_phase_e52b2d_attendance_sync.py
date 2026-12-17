import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_ROOT) not in sys.path:
    sys.path.insert(0, str(DESKTOP_ROOT))

from core.session import Session  # noqa: E402
from services.attendance_sync_service import (  # noqa: E402
    AttendanceAuthenticationError,
    AttendanceBadRequestError,
    AttendanceInvalidResponseError,
    AttendanceNetworkError,
    AttendanceRetryableServerError,
    AttendanceSyncInProgressError,
    AttendanceSyncService,
    compute_retry_delay_seconds,
)
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402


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
        call = {
            "method": method,
            "url": url,
            "params": params,
            "json": json,
            "headers": headers,
            "timeout": timeout,
        }
        self.calls.append(call)
        result = self._handler(call)
        if isinstance(result, Exception):
            raise result
        return result


class FakeUtcClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class TestPhaseE52b2dAttendanceSync(unittest.TestCase):
    def setUp(self):
        Session.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "attendance_sync_test.db"
        self.cred_store = MockCredentialStore()
        db_key = self.cred_store.get_or_create_db_key("lpu", "gate-cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=db_key)
        self.local_db.initialize()
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="gate-cam-01",
            device_name="Main Gate",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "device-secret-xyz")
        self.clock = FakeUtcClock(datetime(2026, 12, 11, 6, 0, 0, tzinfo=timezone.utc))

    def tearDown(self):
        Session.clear()
        self.tmpdir.cleanup()

    def _token_response(self, token: str = "jwt-att-1") -> MockResponse:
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

    def _make_service(self, handler: Callable[[dict[str, Any]], Any]):
        transport = ScriptedTransport(handler)
        auth_service = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        svc = AttendanceSyncService(
            local_db=self.local_db,
            auth_service=auth_service,
            base_url="https://api.example.com/api/v1",
            transport=transport,
            clock_utc=self.clock,
        )
        return transport, auth_service, svc

    def _read_queue_row(self, client_event_id: str) -> dict[str, Any]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM attendance_queue WHERE client_event_id = ?",
                (client_event_id,),
            ).fetchone()
            return dict(row)
        finally:
            conn.close()

    def test_01_empty_queue(self):
        transport, _, svc = self._make_service(lambda c: self._token_response())
        result = svc.sync_pending_attendance()
        self.assertEqual(
            result,
            {
                "received": 0,
                "synced": 0,
                "terminal_rejected": 0,
                "retry_scheduled": 0,
                "still_pending": 0,
            },
        )
        self.assertEqual(len(transport.calls), 0)

    def test_02_05_single_created_event_preserves_history_in_sqlite(self):
        cid = self.local_db.enqueue_attendance(
            student_id=101,
            device_event_time_utc="2026-12-11T05:59:00+00:00",
            confidence_score=0.95,
        )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            self.assertEqual(call["url"], "https://api.example.com/api/v1/device/attendance/batch")
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 1,
                    "results": [
                        {
                            "client_event_id": cid,
                            "student_id": 101,
                            "success": True,
                            "outcome": "CREATED",
                            "message": "Attendance marked",
                            "attendance_id": 501,
                        }
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(res["synced"], 1)
        self.assertEqual(res["still_pending"], 0)

        row = self._read_queue_row(cid)
        self.assertEqual(row["sync_status"], "SYNCED")
        self.assertEqual(row["server_outcome"], "CREATED")

    def test_03_06_07_multiple_events_duplicate_and_already_marked_today(self):
        c1 = self.local_db.enqueue_attendance(student_id=1, device_event_time_utc="2026-12-11T05:00:00+00:00")
        c2 = self.local_db.enqueue_attendance(student_id=2, device_event_time_utc="2026-12-11T05:01:00+00:00")
        c3 = self.local_db.enqueue_attendance(student_id=3, device_event_time_utc="2026-12-11T05:02:00+00:00")

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 3,
                    "results": [
                        {"client_event_id": c1, "student_id": 1, "success": True, "outcome": "CREATED", "message": "ok"},
                        {"client_event_id": c2, "student_id": 2, "success": True, "outcome": "DUPLICATE_EVENT", "message": "dup"},
                        {"client_event_id": c3, "student_id": 3, "success": True, "outcome": "ALREADY_MARKED_TODAY", "message": "already"},
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(res["received"], 3)
        self.assertEqual(res["synced"], 3)
        self.assertEqual(self._read_queue_row(c2)["server_outcome"], "DUPLICATE_EVENT")
        self.assertEqual(self._read_queue_row(c3)["server_outcome"], "ALREADY_MARKED_TODAY")

    def test_04_maximum_batch_size_100(self):
        for i in range(1, 106):
            self.local_db.enqueue_attendance(
                student_id=i,
                device_event_time_utc="2026-12-11T05:00:00+00:00",
            )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            events = call["json"]["events"]
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": len(events),
                    "results": [
                        {
                            "client_event_id": e["client_event_id"],
                            "student_id": e["student_id"],
                            "success": True,
                            "outcome": "CREATED",
                            "message": "ok",
                        }
                        for e in events
                    ],
                },
            )

        transport, _, svc = self._make_service(handler)
        first = svc.sync_pending_attendance(batch_size=100)
        self.assertEqual(first["received"], 100)
        self.assertEqual(first["synced"], 100)
        self.assertEqual(first["still_pending"], 5)

        second = svc.sync_pending_attendance(batch_size=100)
        self.assertEqual(second["received"], 5)
        self.assertEqual(second["synced"], 5)
        self.assertEqual(second["still_pending"], 0)
        self.assertEqual(len(transport.calls), 3)  # 1 token + 2 batch calls

    def test_08_09_10_terminal_rejections(self):
        c1 = self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")
        c2 = self.local_db.enqueue_attendance(student_id=20, device_event_time_utc="2026-12-11T05:01:00+00:00")
        c3 = self.local_db.enqueue_attendance(student_id=30, device_event_time_utc="2026-12-11T05:02:00+00:00")

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 3,
                    "results": [
                        {"client_event_id": c1, "student_id": 10, "success": False, "outcome": "INVALID_STUDENT", "message": "Student not found"},
                        {"client_event_id": c2, "student_id": 20, "success": False, "outcome": "INVALID_TIMESTAMP", "message": "Timestamp out of bounds"},
                        {"client_event_id": c3, "student_id": 30, "success": False, "outcome": "EVENT_ID_PAYLOAD_MISMATCH", "message": "Payload mismatch"},
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(res["terminal_rejected"], 3)
        self.assertEqual(res["synced"], 0)

        for cid, code in ((c1, "INVALID_STUDENT"), (c2, "INVALID_TIMESTAMP"), (c3, "EVENT_ID_PAYLOAD_MISMATCH")):
            row = self._read_queue_row(cid)
            self.assertEqual(row["sync_status"], "TERMINAL_REJECTED")
            self.assertIn(code, row["server_outcome"])

    def test_11_12_partial_response_and_missing_result_schedules_retry(self):
        c1 = self.local_db.enqueue_attendance(student_id=1, device_event_time_utc="2026-12-11T05:00:00+00:00")
        c2 = self.local_db.enqueue_attendance(student_id=2, device_event_time_utc="2026-12-11T05:01:00+00:00")

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 2,
                    "results": [
                        {"client_event_id": c1, "student_id": 1, "success": True, "outcome": "CREATED", "message": "ok"}
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(res["synced"], 1)
        self.assertEqual(res["retry_scheduled"], 1)
        self.assertEqual(res["still_pending"], 1)

        self.assertEqual(self._read_queue_row(c1)["sync_status"], "SYNCED")
        r2 = self._read_queue_row(c2)
        self.assertEqual(r2["sync_status"], "PENDING")
        self.assertEqual(r2["retry_count"], 1)
        self.assertEqual(r2["server_outcome"], "MISSING_RESULT")

    def test_13_14_15_malformed_responses_do_not_acknowledge_events(self):
        c1 = self.local_db.enqueue_attendance(student_id=1, device_event_time_utc="2026-12-11T05:00:00+00:00")
        c2 = self.local_db.enqueue_attendance(student_id=2, device_event_time_utc="2026-12-11T05:01:00+00:00")

        malformed_payloads = [
            # Duplicate response IDs
            {
                "device_id": 15,
                "institute_id": 1,
                "total_received": 2,
                "results": [
                    {"client_event_id": c1, "student_id": 1, "success": True, "outcome": "CREATED", "message": "ok"},
                    {"client_event_id": c1, "student_id": 1, "success": True, "outcome": "CREATED", "message": "dup"},
                ],
            },
            # Unknown event ID
            {
                "device_id": 15,
                "institute_id": 1,
                "total_received": 1,
                "results": [
                    {"client_event_id": "unknown-uuid", "student_id": 1, "success": True, "outcome": "CREATED", "message": "ok"},
                ],
            },
            # Student ID mismatch
            {
                "device_id": 15,
                "institute_id": 1,
                "total_received": 1,
                "results": [
                    {"client_event_id": c1, "student_id": 999, "success": True, "outcome": "CREATED", "message": "ok"},
                ],
            },
        ]

        idx = {"n": 0}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            payload = malformed_payloads[idx["n"]]
            idx["n"] += 1
            return MockResponse(200, payload)

        _, _, svc = self._make_service(handler)
        for _ in malformed_payloads:
            with self.assertRaises(AttendanceInvalidResponseError):
                svc.sync_pending_attendance()
            self.assertEqual(self._read_queue_row(c1)["sync_status"], "PENDING")
            self.assertEqual(self._read_queue_row(c2)["sync_status"], "PENDING")

    def test_16_20_21_network_error_retry_backoff_and_stable_id_and_timestamp(self):
        original_time = "2026-12-11T04:15:30+00:00"
        cid = self.local_db.enqueue_attendance(
            student_id=42,
            device_event_time_utc=original_time,
            confidence_score=0.91,
        )

        attempts = {"n": 0}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            attempts["n"] += 1
            if attempts["n"] == 1:
                return requests.Timeout("Connection timed out")
            evt = call["json"]["events"][0]
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 1,
                    "results": [
                        {
                            "client_event_id": evt["client_event_id"],
                            "student_id": evt["student_id"],
                            "success": True,
                            "outcome": "CREATED",
                            "message": "ok",
                        }
                    ],
                },
            )

        transport, _, svc = self._make_service(handler)
        with self.assertRaises(AttendanceNetworkError):
            svc.sync_pending_attendance()

        row_after_fail = self._read_queue_row(cid)
        self.assertEqual(row_after_fail["sync_status"], "PENDING")
        self.assertEqual(row_after_fail["retry_count"], 1)
        expected_retry_at = (self.clock.now + timedelta(seconds=compute_retry_delay_seconds(0))).isoformat()
        self.assertEqual(row_after_fail["next_retry_at"], expected_retry_at)

        # Before backoff expires -> not eligible
        res_too_early = svc.sync_pending_attendance()
        self.assertEqual(res_too_early["received"], 0)
        self.assertEqual(res_too_early["still_pending"], 1)

        # Advance past 5s backoff -> retries with exact same client_event_id and original timestamp
        self.clock.advance(6)
        res_ok = svc.sync_pending_attendance()
        self.assertEqual(res_ok["synced"], 1)
        batch_call = [c for c in transport.calls if c["url"].endswith("/device/attendance/batch")][-1]
        self.assertEqual(batch_call["json"]["events"][0]["client_event_id"], cid)
        self.assertEqual(batch_call["json"]["events"][0]["device_event_time"], original_time)

    def test_17_http_429_and_5xx_retry_scheduling_and_400_no_retry_loop(self):
        cid = self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")
        responses = [
            MockResponse(429, {"detail": "Rate limited"}),
            MockResponse(503, {"detail": "Service unavailable"}),
            MockResponse(400, {"detail": "Bad batch payload"}),
        ]

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return responses.pop(0)

        _, _, svc = self._make_service(handler)

        with self.assertRaises(AttendanceRetryableServerError):
            svc.sync_pending_attendance()
        self.assertEqual(self._read_queue_row(cid)["retry_count"], 1)

        self.clock.advance(10)
        with self.assertRaises(AttendanceRetryableServerError):
            svc.sync_pending_attendance()
        self.assertEqual(self._read_queue_row(cid)["retry_count"], 2)

        self.clock.advance(25)
        with self.assertRaises(AttendanceBadRequestError):
            svc.sync_pending_attendance()
        # 400 preserves event without scheduling further retry
        row = self._read_queue_row(cid)
        self.assertEqual(row["sync_status"], "PENDING")
        self.assertEqual(row["retry_count"], 2)

    def test_18_http_401_refreshes_once_and_retries(self):
        cid = self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")
        tok_n = {"n": 0}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                tok_n["n"] += 1
                return self._token_response(f"jwt-{tok_n['n']}")
            if call["headers"]["Authorization"] == "Bearer jwt-1":
                return MockResponse(401, {"detail": "Expired"})
            self.assertEqual(call["headers"]["Authorization"], "Bearer jwt-2")
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 1,
                    "results": [
                        {"client_event_id": cid, "student_id": 10, "success": True, "outcome": "CREATED", "message": "ok"}
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(tok_n["n"], 2)
        self.assertEqual(res["synced"], 1)

    def test_19_http_403_halts_upload_and_preserves_queue(self):
        cid = self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(403, {"detail": "Device has been suspended"})

        _, _, svc = self._make_service(handler)
        with self.assertRaises(AttendanceAuthenticationError):
            svc.sync_pending_attendance()

        self.assertEqual(self.local_db.load_device_config()["device_status"], "SUSPENDED")
        self.assertEqual(self._read_queue_row(cid)["sync_status"], "PENDING")

    def test_22_human_session_remains_separate(self):
        Session.set("human-jwt-token", {"id": 1, "role": "INSTITUTE_ADMIN"})
        cid = self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response("device-only-jwt")
            self.assertEqual(call["headers"]["Authorization"], "Bearer device-only-jwt")
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 1,
                    "results": [
                        {"client_event_id": cid, "student_id": 10, "success": True, "outcome": "CREATED", "message": "ok"}
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        res = svc.sync_pending_attendance()
        self.assertEqual(res["synced"], 1)
        self.assertEqual(Session.token, "human-jwt-token")

    def test_concurrent_attendance_uploads_prevented(self):
        self.local_db.enqueue_attendance(student_id=10, device_event_time_utc="2026-12-11T05:00:00+00:00")
        entered = threading.Event()
        release = threading.Event()

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            entered.set()
            release.wait(timeout=5.0)
            cid = call["json"]["events"][0]["client_event_id"]
            return MockResponse(
                200,
                {
                    "device_id": 15,
                    "institute_id": 1,
                    "total_received": 1,
                    "results": [
                        {"client_event_id": cid, "student_id": 10, "success": True, "outcome": "CREATED", "message": "ok"}
                    ],
                },
            )

        _, _, svc = self._make_service(handler)
        errors: list[Exception] = []

        def worker():
            try:
                svc.sync_pending_attendance()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0))

        with self.assertRaises(AttendanceSyncInProgressError):
            svc.sync_pending_attendance()

        release.set()
        t.join(timeout=2.0)
        self.assertEqual(errors, [])

    def test_embedding_sync_lock_no_deadlock_on_sync_to_snapshot_to_incremental(self):
        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 5,
                        "items": [],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if call["url"].endswith("/device/embeddings/changes"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 5,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )
            raise AssertionError(f"Unexpected URL: {call['url']}")

        transport = ScriptedTransport(handler)
        auth_svc = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.local_db,
            auth_service=auth_svc,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        # sync() -> _sync_full_snapshot_locked() -> _sync_incremental_locked() without deadlock
        res = emb_sync.sync()
        self.assertEqual(res["mode"], "full_snapshot")
        self.assertFalse(emb_sync.get_sync_status()["sync_running"])


if __name__ == "__main__":
    unittest.main()
