import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.camera_service import CameraService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.device_coordinator import (  # noqa: E402
    CoordinatorNetworkError,
    CoordinatorNotReadyError,
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402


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
        res = self._handler(call)
        if isinstance(res, Exception):
            raise res
        return res


class FakeVideoCapture:
    def __init__(self, frame: np.ndarray) -> None:
        self._frame = frame
        self._opened = True
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray]:
        return True, self._frame

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class TestPhaseE52c5DeviceCoordinator(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "coord_test.db"
        self.cred_store = MockCredentialStore()
        key = self.cred_store.get_or_create_db_key("lpu", "cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=key)
        self.local_db.initialize()
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam 01",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.cred_store.set_device_secret("lpu", "cam-01", "secret-123")
        self.frame = np.zeros((8, 8, 3), dtype=np.uint8)
        self.fake_cap = FakeVideoCapture(self.frame)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _vec(self, base: float) -> np.ndarray:
        return np.array([round(base + i * 0.001, 5) for i in range(128)], dtype=np.float64)

    def _token_resp(self) -> MockResponse:
        return MockResponse(
            200,
            {
                "access_token": "dev-jwt-1",
                "token_type": "bearer",
                "expires_in": 900,
                "device_id": 15,
                "institute_id": 1,
            },
        )

    def _me_resp(self, status: str = "ACTIVE") -> MockResponse:
        return MockResponse(
            200,
            {
                "device_id": 15,
                "institute_id": 1,
                "device_identifier": "cam-01",
                "device_name": "Gate Cam 01",
                "status": status,
                "credential_version": 1,
            },
        )

    def _make_coordinator(
        self,
        handler: Callable[[dict[str, Any]], Any],
        *,
        face_locations_fn: Optional[Callable[[np.ndarray], list]] = None,
        face_encodings_fn: Optional[Callable[[np.ndarray, list], list]] = None,
        cooldown_seconds: float = 30.0,
    ) -> DeviceCoordinator:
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
        rec = LocalRecognitionService(
            local_db=self.local_db,
            cooldown_seconds=cooldown_seconds,
        )
        cam = CameraService(
            capture_factory=lambda idx: self.fake_cap,
            face_locations_fn=face_locations_fn or (lambda rgb: [(1, 5, 5, 1)]),
            face_encodings_fn=face_encodings_fn or (lambda rgb, locs: [self._vec(0.1)]),
        )
        return DeviceCoordinator(
            local_db=self.local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
        )

    def test_01_02_03_04_startup_snapshot_incremental_recognition_and_enqueue(self):
        v1 = self._vec(0.1)
        v2 = self._vec(0.6)
        phase = {"step": "init"}

        def handler(call: dict[str, Any]):
            url = call["url"]
            if url.endswith("/device/auth/token"):
                return self._token_resp()
            if url.endswith("/device/me"):
                return self._me_resp("ACTIVE")
            if url.endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 10,
                        "items": [
                            {
                                "student_id": 101,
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
                if phase["step"] == "init":
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "next_cursor": 10,
                            "has_more": False,
                            "resync_required": False,
                            "watermark": 0,
                            "changes": [],
                        },
                    )
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 12,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [
                            {
                                "change_id": 11,
                                "change_type": "UPSERT",
                                "student_id": 102,
                                "model_version": "dlib-128d",
                                "embedding_id": 2,
                                "embedding": json.dumps(v2.tolist()),
                            },
                            {
                                "change_id": 12,
                                "change_type": "DELETE",
                                "student_id": 101,
                                "model_version": "dlib-128d",
                            },
                        ],
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        live_vec = {"v": v1}
        coord = self._make_coordinator(
            handler,
            face_encodings_fn=lambda rgb, locs: [live_vec["v"]],
        )
        status = coord.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.server_authorized)
        self.assertFalse(status.offline_mode)
        self.assertEqual(status.cached_embeddings, 1)
        self.assertEqual(status.last_cursor, 10)

        # Recognize student 101 -> enqueued
        r1 = coord.capture_and_recognize()
        self.assertEqual(r1.capture_status, "OK")
        self.assertTrue(r1.recognized)
        self.assertTrue(r1.enqueued)
        self.assertEqual(r1.student_id, 101)
        self.assertEqual(coord.get_status().pending_attendance, 1)

        # Incremental sync adds 102 and deletes 101 -> cache reloads
        phase["step"] = "inc"
        coord.sync_incremental_embeddings()
        self.assertEqual(coord.get_status().cached_embeddings, 1)
        self.assertEqual(coord.get_status().last_cursor, 12)

        # Deleted student 101 is now Unknown Person
        r_del = coord.capture_and_recognize()
        self.assertFalse(r_del.recognized)
        self.assertFalse(r_del.enqueued)

        # New student 102 is recognized and enqueued
        live_vec["v"] = v2
        r2 = coord.capture_and_recognize()
        self.assertTrue(r2.recognized)
        self.assertTrue(r2.enqueued)
        self.assertEqual(r2.student_id, 102)
        self.assertEqual(coord.get_status().pending_attendance, 2)
        coord.shutdown()

    def test_05_06_no_face_multiple_faces_and_unknown_person(self):
        v1 = self._vec(0.1)
        locs_mode = {"locs": []}
        enc_vec = {"v": v1}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_resp()
            if call["url"].endswith("/device/me"):
                return self._me_resp("ACTIVE")
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 5,
                        "items": [
                            {
                                "student_id": 101,
                                "embedding_id": 1,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(v1.tolist()),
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
                    "model_version": "dlib-128d",
                    "next_cursor": 5,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        coord = self._make_coordinator(
            handler,
            face_locations_fn=lambda rgb: locs_mode["locs"],
            face_encodings_fn=lambda rgb, locs: [enc_vec["v"]],
        )
        coord.startup()

        # NO_FACE
        locs_mode["locs"] = []
        r_none = coord.capture_and_recognize()
        self.assertEqual(r_none.capture_status, "NO_FACE")
        self.assertFalse(r_none.enqueued)

        # MULTIPLE_FACES
        locs_mode["locs"] = [(0, 2, 2, 0), (3, 5, 5, 3)]
        r_multi = coord.capture_and_recognize()
        self.assertEqual(r_multi.capture_status, "MULTIPLE_FACES")
        self.assertFalse(r_multi.enqueued)

        # Unknown Person
        locs_mode["locs"] = [(0, 4, 4, 0)]
        enc_vec["v"] = self._vec(5.0)
        r_unk = coord.capture_and_recognize()
        self.assertEqual(r_unk.capture_status, "OK")
        self.assertFalse(r_unk.recognized)
        self.assertFalse(r_unk.enqueued)
        self.assertEqual(coord.get_status().pending_attendance, 0)

    def test_07_08_09_offline_startup_with_and_without_prior_cache(self):
        # Without prior sync state -> network error must NOT mark coordinator ready
        coord_no_cache = self._make_coordinator(
            lambda c: requests.ConnectionError("Offline")
        )
        with self.assertRaises((CoordinatorNetworkError, CoordinatorSecurityError)):
            coord_no_cache.startup()
        self.assertFalse(coord_no_cache.get_status().ready)

        # Seed trustworthy prior authorized & synced state
        v1 = self._vec(0.2)
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 201,
                    "model_version": "dlib-128d",
                    "embedding_id": 10,
                    "embedding": json.dumps(v1.tolist()),
                }
            ],
            next_cursor=1,
        )
        self.local_db.update_device_status("ACTIVE", last_sync_at="2026-12-11T07:00:00+00:00")
        from datetime import datetime, timezone
        self.local_db.record_device_authorization(authorized_at_utc=datetime.now(timezone.utc).isoformat())

        coord_offline = self._make_coordinator(
            lambda c: requests.ConnectionError("Offline"),
            face_encodings_fn=lambda rgb, locs: [v1],
        )
        status = coord_offline.startup()
        self.assertTrue(status.ready)
        self.assertFalse(status.server_authorized)
        self.assertTrue(status.offline_mode)
        self.assertEqual(status.cached_embeddings, 1)

        rec = coord_offline.capture_and_recognize()
        self.assertTrue(rec.recognized)
        self.assertTrue(rec.enqueued)
        self.assertEqual(coord_offline.get_status().pending_attendance, 1)

    def test_10_11_12_13_14_security_blocks_clear_cache_release_camera_and_preserve_queue(self):
        v1 = self._vec(0.1)
        pending_cid = self.local_db.enqueue_attendance(
            student_id=101,
            device_event_time_utc="2026-12-11T07:00:00+00:00",
        )

        for detail, expected_reason in (
            ("Device is not active (status: SUSPENDED)", "DEVICE_SUSPENDED"),
            ("Device has been revoked", "DEVICE_REVOKED"),
            ("Institute is not approved", "INSTITUTE_NOT_APPROVED"),
        ):
            self.local_db.update_device_status("ACTIVE", last_sync_at="2026-12-11T07:00:00+00:00")
            from datetime import datetime, timezone
            self.local_db.record_device_authorization(authorized_at_utc=datetime.now(timezone.utc).isoformat())
            self.fake_cap = FakeVideoCapture(self.frame)
            mode = {"block": False}

            def handler(call: dict[str, Any]):
                if call["url"].endswith("/device/auth/token"):
                    return self._token_resp()
                if mode["block"]:
                    return MockResponse(403, {"detail": detail})
                if call["url"].endswith("/device/me"):
                    return self._me_resp("ACTIVE")
                if call["url"].endswith("/device/embeddings/snapshot"):
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "snapshot_cursor": 10,
                            "items": [
                                {
                                    "student_id": 101,
                                    "embedding_id": 1,
                                    "model_version": "dlib-128d",
                                    "embedding": json.dumps(v1.tolist()),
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
                        "model_version": "dlib-128d",
                        "next_cursor": 10,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )

            coord = self._make_coordinator(handler)
            coord.startup()
            coord.capture_and_recognize()  # opens camera
            self.assertTrue(coord.get_status().camera_opened)

            # Now server blocks with 403
            mode["block"] = True
            with self.assertRaises(CoordinatorSecurityError) as ctx:
                coord.upload_pending_attendance()
            self.assertEqual(ctx.exception.reason, expected_reason)

            st = coord.get_status()
            self.assertFalse(st.ready)
            self.assertFalse(st.server_authorized)
            self.assertEqual(st.block_reason, expected_reason)
            self.assertEqual(st.cached_embeddings, 0)
            self.assertFalse(st.camera_opened)
            self.assertGreaterEqual(self.fake_cap.release_calls, 1)

            with self.assertRaises(CoordinatorNotReadyError):
                coord.capture_and_recognize()

            # Pending attendance and stored device secret are preserved
            pending_ids = [r["client_event_id"] for r in self.local_db.get_pending_attendance()]
            self.assertIn(pending_cid, pending_ids)
            self.assertEqual(self.cred_store.get_device_secret("lpu", "cam-01"), "secret-123")

    def test_15_concurrent_sync_and_recognition_safe(self):
        v1 = self._vec(0.1)
        entered_sync = threading.Event()
        release_sync = threading.Event()
        phase = {"inc": False}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_resp()
            if call["url"].endswith("/device/me"):
                return self._me_resp("ACTIVE")
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 1,
                        "items": [
                            {
                                "student_id": 101,
                                "embedding_id": 1,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(v1.tolist()),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if phase["inc"]:
                entered_sync.set()
                release_sync.wait(timeout=5.0)
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 1,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        coord = self._make_coordinator(handler, cooldown_seconds=0.0)
        coord.startup()
        phase["inc"] = True

        errors: list[Exception] = []

        def sync_worker():
            try:
                coord.sync_incremental_embeddings()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=sync_worker)
        t.start()
        self.assertTrue(entered_sync.wait(timeout=2.0))

        # Recognition continues using existing cache while incremental sync is in flight
        rec = coord.capture_and_recognize()
        self.assertTrue(rec.recognized)

        release_sync.set()
        t.join(timeout=2.0)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
