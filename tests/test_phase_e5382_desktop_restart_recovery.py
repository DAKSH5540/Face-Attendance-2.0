import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from cryptography.exceptions import InvalidTag
from PySide6.QtWidgets import QApplication

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.attendance_sync_service import AttendanceSyncService  # noqa: E402
from services.camera_service import CameraService  # noqa: E402
from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.device_coordinator import CoordinatorSecurityError, DeviceCoordinator  # noqa: E402
from services.embedding_sync_service import EmbeddingSyncService  # noqa: E402
from services.local_db import LocalDatabase  # noqa: E402
from services.local_recognition_service import LocalRecognitionService  # noqa: E402
from services.student_metadata_sync_service import StudentMetadataSyncService  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


class _MemoryCredentialStore(CredentialStore):
    """Isolated in-memory credential store simulating persisted macOS Keychain."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}
        self._db_keys: dict[str, bytes] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._secrets[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._secrets.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._secrets.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        k = _account_key(institute_slug, device_identifier, "db_key")
        if k not in self._db_keys:
            self._db_keys[k] = os.urandom(32)
        return self._db_keys[k]

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        return self._db_keys.get(_account_key(institute_slug, device_identifier, "db_key"))

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._db_keys.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class _FakeHTTPResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> Any:
        return self._payload


class _ToggleNetworkTransport:
    def __init__(self) -> None:
        self.online = False
        self.uploaded_batches: list[list[dict[str, Any]]] = []

    def request(self, method: str, url: str, **kwargs) -> _FakeHTTPResponse:
        if not self.online:
            raise requests.ConnectionError("Simulated network outage")
        if method == "POST" and url.endswith("/device/auth/token"):
            return _FakeHTTPResponse(
                200,
                {
                    "access_token": "tok-recovered-1",
                    "token_type": "bearer",
                    "expires_in": 900,
                    "device_id": 10,
                    "institute_id": 1,
                },
            )
        if method == "GET" and url.endswith("/device/me"):
            return _FakeHTTPResponse(
                200,
                {
                    "device_id": 10,
                    "institute_id": 1,
                    "device_identifier": "DEV-REC-1",
                    "device_name": "Recovery Gate",
                    "status": "ACTIVE",
                    "credential_version": 1,
                },
            )
        if method == "GET" and url.endswith("/device/embeddings/changes"):
            return _FakeHTTPResponse(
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
        if method == "GET" and url.endswith("/device/students/changes"):
            return _FakeHTTPResponse(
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
        if method == "POST" and url.endswith("/device/attendance/batch"):
            events = kwargs["json"]["events"]
            self.uploaded_batches.append(events)
            return _FakeHTTPResponse(
                200,
                {
                    "device_id": 10,
                    "institute_id": 1,
                    "total_received": len(events),
                    "results": [
                        {
                            "client_event_id": evt["client_event_id"],
                            "student_id": evt["student_id"],
                            "success": True,
                            "outcome": "CREATED",
                            "message": "Attendance marked",
                            "attendance_id": idx + 1,
                            "attendance_date": "2026-12-12",
                            "check_in_time": evt["device_event_time"],
                            "server_received_at": "2026-12-12T00:00:00+00:00",
                        }
                        for idx, evt in enumerate(events)
                    ],
                },
            )
        return _FakeHTTPResponse(404, {"detail": f"Unhandled {method} {url}"})


class _NoOpCamera(CameraService):
    def open(self) -> None:
        self._opened = True

    def release(self) -> None:
        self._opened = False

    def is_opened(self) -> bool:
        return bool(getattr(self, "_opened", False))


class PhaseE5382DesktopRestartRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "recovery_local.db"
        self.cred_store = _MemoryCredentialStore()
        self.db_key = self.cred_store.get_or_create_db_key("_local_db", "encryption_key")
        self.cred_store.set_device_secret("rec-inst", "DEV-REC-1", "test-secret-xyz")
        self.transport = _ToggleNetworkTransport()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _build_stack(self, *, clock_fn=None):
        utc_clock = clock_fn or (lambda: datetime.now(timezone.utc))
        local_db = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        local_db.initialize()
        auth = DeviceAuthService(
            local_db=local_db,
            credential_store=self.cred_store,
            base_url="http://test/api/v1",
            transport=self.transport,
            utc_clock=utc_clock,
        )
        emb_sync = EmbeddingSyncService(
            local_db=local_db,
            auth_service=auth,
            base_url="http://test/api/v1",
            transport=self.transport,
        )
        meta_sync = StudentMetadataSyncService(
            local_db=local_db,
            auth_service=auth,
            base_url="http://test/api/v1",
            transport=self.transport,
        )
        att_sync = AttendanceSyncService(
            local_db=local_db,
            auth_service=auth,
            base_url="http://test/api/v1",
            transport=self.transport,
            clock_utc=utc_clock,
        )
        recog = LocalRecognitionService(local_db=local_db)
        cam = _NoOpCamera()
        coord = DeviceCoordinator(
            local_db=local_db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=recog,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
            utc_clock=utc_clock,
        )
        return local_db, auth, att_sync, coord

    def _seed_enrolled_state(self, local_db: LocalDatabase, *, auth_age_hours: float = 1.0):
        now = datetime.now(timezone.utc)
        auth_ts = (now - timedelta(hours=auth_age_hours)).isoformat()
        local_db.save_device_config(
            institute_slug="rec-inst",
            institute_id=1,
            device_id=10,
            device_identifier="DEV-REC-1",
            device_name="Recovery Gate",
            timezone_name="UTC",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at=now.isoformat(),
        )
        local_db.record_device_authorization(authorized_at_utc=auth_ts)
        local_db.upsert_active_embedding(
            student_id=101,
            embedding_id=501,
            model_version="dlib-128d",
            embedding_str=json.dumps([0.1] * 128),
            updated_at=now.isoformat(),
        )
        local_db.save_sync_cursor(
            model_version="dlib-128d",
            last_cursor=1,
            snapshot_in_progress=False,
        )
        local_db.upsert_student_metadata_staging(
            student_id=101,
            student_name="Recovery Student",
            roll_number="R-101",
            class_name="10",
            section_name="A",
            student_status="ACTIVE",
        )
        local_db.commit_student_snapshot_atomically(snapshot_cursor=1)

    def test_01_offline_to_online_restart_recovery(self):
        # 1-4: Initialize offline, enqueue attendance, verify PENDING
        db1, _auth1, _att1, coord1 = self._build_stack()
        self._seed_enrolled_state(db1, auth_age_hours=1.0)
        self.transport.online = False
        st1 = coord1.startup()
        self.assertTrue(st1.ready)
        self.assertTrue(st1.offline_mode)

        now_iso = datetime.now(timezone.utc).isoformat()
        eid1 = db1.enqueue_attendance(student_id=101, device_event_time_utc=now_iso, confidence_score=0.91)
        eid2 = db1.enqueue_attendance(student_id=101, device_event_time_utc=now_iso, confidence_score=0.94)
        pending = db1.get_pending_attendance()
        self.assertEqual([r["client_event_id"] for r in pending], [eid1, eid2])

        # 5: Cleanly shut down service instances
        coord1.shutdown()

        # 6-7: Reinitialize fresh service instances using same DB and Keychain store
        db2, _auth2, att2, coord2 = self._build_stack()
        st2 = coord2.startup()
        self.assertTrue(st2.ready)
        self.assertTrue(st2.offline_mode)
        pending_after_restart = db2.get_pending_attendance()
        self.assertEqual([r["client_event_id"] for r in pending_after_restart], [eid1, eid2])

        # 8-12: Restore network, authenticate, sync, verify SYNCED & zero loss
        self.transport.online = True
        sync_res = coord2.run_periodic_sync()
        self.assertEqual(sync_res["status"], "ok")
        self.assertEqual(sync_res["attendance"]["synced"], 2)
        self.assertEqual(db2.get_pending_attendance(), [])
        self.assertEqual(att2.get_attendance_sync_status()["synced"], 2)
        coord2.shutdown()

    def test_02_encrypted_cache_recovery_corruption_and_wrong_key(self):
        db1 = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        db1.initialize()
        self._seed_enrolled_state(db1)

        # Fresh LocalDatabase with persisted Keychain key decrypts both caches
        persisted_key = self.cred_store.get_db_key("_local_db", "encryption_key")
        self.assertIsNotNone(persisted_key)
        db2 = LocalDatabase(db_path=self.db_path, encryption_key=persisted_key)
        embs = db2.read_active_embeddings("dlib-128d")
        self.assertEqual(len(embs), 1)
        self.assertEqual(len(json.loads(embs[0]["embedding"])), 128)
        meta = db2.get_student_metadata(101)
        self.assertEqual(meta["student_name"], "Recovery Student")

        # Incorrect key must fail decryption and NOT silently replace cache
        wrong_db = LocalDatabase(db_path=self.db_path, encryption_key=os.urandom(32))
        with self.assertRaises(InvalidTag):
            wrong_db.read_active_embeddings("dlib-128d")
        with self.assertRaises(InvalidTag):
            wrong_db.get_student_metadata(101)

        # Missing / invalid-length key rejected
        with self.assertRaises(ValueError):
            LocalDatabase(db_path=self.db_path, encryption_key=b"")

        # Original key still decrypts intact cache
        self.assertEqual(len(db2.read_active_embeddings("dlib-128d")), 1)
        self.assertEqual(db2.get_student_metadata(101)["roll_number"], "R-101")

        # Corrupted ciphertext in SQLite rejected
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE active_embeddings SET encrypted_embedding = X'00112233445566778899AABBCCDDEEFF'")
            conn.execute("UPDATE student_metadata SET encrypted_metadata = X'00112233445566778899AABBCCDDEEFF'")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(InvalidTag):
            db2.read_active_embeddings("dlib-128d")
        with self.assertRaises(InvalidTag):
            db2.get_student_metadata(101)

    def test_03_expired_authorization_preserves_pending_attendance_until_reauth(self):
        db1, _auth1, _att1, coord1 = self._build_stack()
        self._seed_enrolled_state(db1, auth_age_hours=25.0)  # > 24h
        eid = db1.enqueue_attendance(
            student_id=101,
            device_event_time_utc=datetime.now(timezone.utc).isoformat(),
            confidence_score=0.90,
        )
        coord1.shutdown()

        # Restart offline with expired auth -> recognition blocked, queue intact
        self.transport.online = False
        db2, _auth2, att2, coord2 = self._build_stack()
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coord2.startup()
        self.assertEqual(ctx.exception.reason, "OFFLINE_AUTH_EXPIRED")
        st = coord2.get_status()
        self.assertFalse(st.ready)
        self.assertEqual(st.block_reason, "OFFLINE_AUTH_EXPIRED")
        self.assertEqual([r["client_event_id"] for r in db2.get_pending_attendance()], [eid])

        # Restore network -> reauthorization succeeds & pending attendance syncs
        self.transport.online = True
        sync_res = coord2.run_periodic_sync()
        self.assertEqual(sync_res["status"], "ok")
        self.assertTrue(coord2.get_status().ready)
        self.assertEqual(sync_res["attendance"]["synced"], 1)
        self.assertEqual(db2.get_pending_attendance(), [])
        self.assertEqual(att2.get_attendance_sync_status()["synced"], 1)
        coord2.shutdown()

    def test_04_lifecycle_restarts_and_abrupt_process_termination(self):
        # Repeated MainWindow init & clean shutdown leaves zero active workers
        for _ in range(3):
            db, _auth, _att, coord = self._build_stack()
            self._seed_enrolled_state(db, auth_age_hours=1.0)
            win = MainWindow(
                coordinator=coord,
                local_db=db,
                enable_periodic_sync=True,
                periodic_sync_interval_ms=60_000,
            )
            win.close()
            self.assertFalse(win._periodic_sync_timer.isActive())
            self.assertEqual([w for w in win._active_workers if w.isRunning()], [])
            self.assertFalse(coord.camera_service.is_opened())

        # Abrupt process termination via os._exit(1) after enqueuing attendance
        script = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(DESKTOP_DIR)!r})\n"
            "from services.local_db import LocalDatabase\n"
            f"db = LocalDatabase(db_path={str(self.db_path)!r}, encryption_key=bytes.fromhex({self.db_key.hex()!r}))\n"
            "db.initialize()\n"
            "db.enqueue_attendance(student_id=101, device_event_time_utc='2026-12-12T00:00:00+00:00', client_event_id='abrupt-evt-1')\n"
            "os._exit(1)\n"
        )
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)

        reopened = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        ok, detail = reopened.check_integrity()
        self.assertTrue(ok, detail)
        self.assertEqual(reopened.get_journal_mode().lower(), "wal")
        pending = reopened.get_pending_attendance()
        self.assertEqual([r["client_event_id"] for r in pending], ["abrupt-evt-1"])


if __name__ == "__main__":
    unittest.main()
