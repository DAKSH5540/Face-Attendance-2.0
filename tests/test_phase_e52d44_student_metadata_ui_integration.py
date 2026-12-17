import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from PySide6.QtWidgets import QApplication  # noqa: E402
from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.camera_service import CameraService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.device_coordinator import (  # noqa: E402
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402
from services.student_metadata_sync_service import StudentMetadataSyncService  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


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
        res = self._handler({"method": method, "url": url, "params": params, "json": json, "headers": headers})
        if isinstance(res, Exception):
            raise res
        return res


class FakeVideoCapture:
    def __init__(self, *, opened: bool = True) -> None:
        self._opened = opened
        self._frame = np.zeros((16, 16, 3), dtype=np.uint8)
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self):
        return (True, self._frame) if self._opened else (False, None)

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class TestPhaseE52d44StudentMetadataUiIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e52d44_test.db"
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
        self.fake_cap = FakeVideoCapture(opened=True)
        self.cam_open_calls = 0

    def tearDown(self):
        self.tmpdir.cleanup()

    def _vec(self, base: float) -> np.ndarray:
        return np.array([round(base + i * 0.001, 5) for i in range(128)], dtype=np.float64)

    def _build_stack(
        self,
        handler: Callable[[dict[str, Any]], Any],
        *,
        face_locations_fn: Optional[Callable[[np.ndarray], list]] = None,
        face_encodings_fn: Optional[Callable[[np.ndarray, list], list]] = None,
    ):
        transport = ScriptedTransport(handler)
        auth = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        att_sync = AttendanceSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.local_db,
            auth_service=auth,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        rec = LocalRecognitionService(local_db=self.local_db, cooldown_seconds=30.0)

        def cap_factory(_idx: int):
            self.cam_open_calls += 1
            return self.fake_cap

        cam = CameraService(
            capture_factory=cap_factory,
            face_locations_fn=face_locations_fn or (lambda rgb: [(1, 8, 8, 1)]),
            face_encodings_fn=face_encodings_fn or (lambda rgb, locs: [self._vec(0.1)]),
        )
        coord = DeviceCoordinator(
            local_db=self.local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
        )
        enroll_svc = DeviceEnrollmentService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        return coord, enroll_svc

    def _wait_until(self, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        self.app.processEvents()
        self.assertTrue(predicate(), "Timed out waiting for Qt condition")

    def _base_handler(self, v1: np.ndarray, *, meta_items=None, meta_exc=None, meta_403=False):
        def handler(call: dict[str, Any]):
            url = call["url"]
            if url.endswith("/device/auth/token"):
                return MockResponse(
                    200,
                    {
                        "access_token": "jwt-1",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 15,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/device/me"):
                return MockResponse(
                    200,
                    {
                        "device_id": 15,
                        "institute_id": 1,
                        "device_identifier": "cam-01",
                        "device_name": "Gate Cam",
                        "status": "ACTIVE",
                        "credential_version": 1,
                    },
                )
            if url.endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 5,
                        "items": [
                            {
                                "student_id": 102,
                                "embedding_id": 1,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(v1.tolist()),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/embeddings/changes"):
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
            if url.endswith("/device/students/snapshot"):
                if meta_403:
                    return MockResponse(403, {"detail": "Device has been suspended"})
                if meta_exc is not None:
                    raise meta_exc
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "snapshot_cursor": 10,
                        "items": meta_items if meta_items is not None else [],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/students/changes"):
                if meta_403:
                    return MockResponse(403, {"detail": "Device has been suspended"})
                if meta_exc is not None:
                    raise meta_exc
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "next_cursor": 10,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        return handler

    def test_01_startup_performs_embedding_and_metadata_sync(self):
        v1 = self._vec(0.1)
        coord, _ = self._build_stack(
            self._base_handler(
                v1,
                meta_items=[
                    {
                        "student_id": 102,
                        "student_name": "Rahul Sharma",
                        "roll_number": "102",
                        "class_name": "Class 10",
                        "section_name": "A",
                        "student_status": "ACTIVE",
                    }
                ],
            )
        )
        st = coord.startup()
        self.assertTrue(st.ready)
        self.assertTrue(st.initial_sync_complete)
        self.assertTrue(st.embedding_cache_available)
        self.assertTrue(st.metadata_cache_available)
        self.assertFalse(st.metadata_degraded)
        self.assertEqual(st.metadata_cursor, 10)
        self.assertEqual(coord.lookup_student_metadata(102)["student_name"], "Rahul Sharma")

    def test_02_03_04_metadata_failure_preserves_caches_and_queue(self):
        v1 = self._vec(0.1)
        event_id = self.local_db.enqueue_attendance(
            student_id=102, device_event_time_utc="2026-12-11T10:00:00+00:00"
        )
        self.local_db.apply_student_changes_atomically(
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 102,
                    "student_name": "Cached Rahul",
                    "roll_number": "102",
                    "class_name": "Class 10",
                    "section_name": "A",
                    "student_status": "ACTIVE",
                }
            ],
            next_cursor=1,
        )

        coord, _ = self._build_stack(
            self._base_handler(v1, meta_exc=requests.ConnectionError("Metadata timeout"))
        )
        st = coord.startup()
        self.assertTrue(st.ready)
        self.assertTrue(st.metadata_degraded)
        self.assertFalse(st.initial_sync_complete)
        self.assertEqual(st.cached_embeddings, 1)
        self.assertEqual(self.local_db.get_student_metadata(102)["student_name"], "Cached Rahul")
        self.assertEqual([r["client_event_id"] for r in self.local_db.get_pending_attendance()], [event_id])

    def test_05_metadata_403_triggers_security_block_and_preserves_queue(self):
        v1 = self._vec(0.1)
        event_id = self.local_db.enqueue_attendance(
            student_id=102, device_event_time_utc="2026-12-11T10:00:00+00:00"
        )
        coord, _ = self._build_stack(self._base_handler(v1, meta_403=True))
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coord.startup()
        self.assertEqual(ctx.exception.reason, "DEVICE_SUSPENDED")
        self.assertFalse(coord.get_status().ready)
        self.assertEqual(coord.get_status().cached_embeddings, 0)
        self.assertEqual([r["client_event_id"] for r in self.local_db.get_pending_attendance()], [event_id])
        self.assertEqual(self.cred_store.get_device_secret("lpu", "cam-01"), "secret-123")

    def test_06_07_08_09_10_11_14_ui_displays_metadata_fallback_and_background_refresh(self):
        v1 = self._vec(0.1)
        meta_state = {"items": [], "inc_changes": []}
        entered_bg = threading.Event()
        release_bg = threading.Event()

        def handler(call: dict[str, Any]):
            url = call["url"]
            if url.endswith("/device/students/changes") and meta_state["inc_changes"]:
                entered_bg.set()
                release_bg.wait(timeout=3.0)
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "next_cursor": 11,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": meta_state["inc_changes"],
                    },
                )
            return self._base_handler(v1, meta_items=meta_state["items"])(call)

        coord, enroll_svc = self._build_stack(handler)
        coord.startup()

        win = MainWindow(
            coordinator=coord,
            enrollment_service=enroll_svc,
            local_db=self.local_db,
        )
        win.attendance_page._recognition_interval_sec = 0.20

        # Enter AttendancePage -> metadata is missing initially -> safe fallback
        win.navigate_to("attendance")
        self._wait_until(lambda: win.attendance_page.current_state in ("ATTENDANCE_QUEUED", "ALREADY_MARKED"))
        self.assertEqual(win.attendance_page.student_label.text(), "Student #102")
        self.assertEqual(
            win.attendance_page.class_section_label.text(),
            "Student details are not synchronized yet",
        )
        self.assertEqual(self.cam_open_calls, 1)

        # Trigger background metadata sync via SyncWorker
        meta_state["inc_changes"] = [
            {
                "change_id": 11,
                "change_type": "UPSERT",
                "student_id": 102,
                "student_name": "Rahul Sharma",
                "roll_number": "102",
                "class_name": "Class 10",
                "section_name": "A",
                "student_status": "ACTIVE",
            }
        ]
        started = win.sync_status_page.start_sync("sync_metadata")
        self.assertTrue(started)
        self.assertTrue(entered_bg.wait(timeout=2.0))
        # Duplicate worker prevented
        self.assertFalse(win.sync_status_page.start_sync("sync_metadata"))

        release_bg.set()
        self._wait_until(lambda: win.attendance_page.student_label.text() == "Rahul Sharma")
        self.assertEqual(win.attendance_page.roll_number_label.text(), "Roll No: 102")
        self.assertEqual(win.attendance_page.class_section_label.text(), "Class 10 - Section A")
        # Camera was NOT restarted during metadata refresh!
        self.assertEqual(self.cam_open_calls, 1)

        # Shutdown waits for all workers safely
        win.close()
        self.assertIsNone(win.attendance_page._worker)
        self.assertFalse(coord.get_status().ready)

    def test_12_13_offline_startup_and_incomplete_metadata_cache(self):
        v1 = self._vec(0.1)
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 102,
                    "model_version": "dlib-128d",
                    "embedding_id": 1,
                    "embedding": json.dumps(v1.tolist()),
                }
            ],
            next_cursor=1,
        )
        self.local_db.update_device_status("ACTIVE", last_sync_at="2026-12-11T10:00:00+00:00")
        from datetime import datetime, timezone
        self.local_db.record_device_authorization(authorized_at_utc=datetime.now(timezone.utc).isoformat())
        # Incomplete metadata snapshot (snapshot_in_progress=True)
        self.local_db.update_student_sync_state(
            0, snapshot_in_progress=True, snapshot_cursor=5, after_student_id=10
        )

        coord, _ = self._build_stack(
            lambda c: requests.ConnectionError("Offline")
        )
        st = coord.startup()
        self.assertTrue(st.ready)
        self.assertTrue(st.offline_mode)
        self.assertFalse(st.metadata_cache_available)
        self.assertFalse(st.initial_sync_complete)
        self.assertTrue(st.metadata_degraded)


if __name__ == "__main__":
    unittest.main()
