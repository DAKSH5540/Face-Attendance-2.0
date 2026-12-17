import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from services.attendance_sync_service import AttendanceSyncService
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.device_enrollment_service import (
    DeviceEnrollmentConflictError,
    DeviceEnrollmentService,
    DeviceEnrollmentSyncInProgressError,
)
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase, PendingAttendanceBlockingTransitionError
from services.student_metadata_sync_service import StudentMetadataSyncService
from services.sync_gate import IdentityTransitionInProgressError


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _CallbackTransport:
    def __init__(self, fn):
        self._fn = fn

    def request(self, method: str, url: str, *, json=None, headers=None, params=None, timeout: float = 15.0):
        return self._fn(method, url, json, headers, params)


def _unit_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=128).astype(np.float64)
    vec /= np.linalg.norm(vec)
    return vec.tolist()


class IdentityTransitionConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "local.db"
        self.cred_store = MockCredentialStore()
        self.db_key = self.cred_store.get_or_create_db_key("_local_db", "encryption_key")
        self.db = LocalDatabase(db_path=self.db_path, encryption_key=self.db_key)
        self.db.initialize()

        self.db.save_device_config(
            institute_slug="inst-a",
            institute_id=1,
            device_id=10,
            device_identifier="kiosk-a",
            device_name="Kiosk A",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
            last_sync_at="2026-12-10T10:00:00Z",
        )
        self.cred_store.set_device_secret("inst-a", "kiosk-a", "secret-a")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_initial_cursors(self) -> None:
        self.db.upsert_staging_embedding(
            student_id=101,
            embedding_id=1001,
            model_version="dlib-128d",
            embedding_str=json.dumps(_unit_vec(1)),
        )
        self.db.commit_snapshot_atomically("dlib-128d", 1)

        self.db.upsert_student_metadata_staging(
            student_id=101,
            student_name="Alice A",
            roll_number="A-01",
            class_name="10",
            section_name="A",
            student_status="ACTIVE",
        )
        self.db.commit_student_snapshot_atomically(1)

    def test_enrollment_waits_for_embedding_sync_and_prevents_stale_write_after_transition(self) -> None:
        self._seed_initial_cursors()
        sync_entered = threading.Event()
        allow_sync_finish = threading.Event()
        events_order: list[str] = []
        order_lock = threading.Lock()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-a",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if "/device/embeddings/changes" in url:
                sync_entered.set()
                self.assertTrue(allow_sync_finish.wait(timeout=5.0))
                with order_lock:
                    events_order.append("sync_response")
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [
                            {
                                "change_id": 2,
                                "change_type": "UPSERT",
                                "student_id": 102,
                                "embedding_id": 1002,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(_unit_vec(2)),
                            }
                        ],
                        "next_cursor": 2,
                        "has_more": False,
                    },
                )
            if url.endswith("/devices/enroll"):
                with order_lock:
                    events_order.append("enroll_response")
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "ACTIVE",
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            transition_timeout=5.0,
        )

        sync_errors: list[BaseException] = []
        enroll_errors: list[BaseException] = []

        def run_sync():
            try:
                emb_sync.sync(model_version="dlib-128d")
                with order_lock:
                    events_order.append("sync_finished")
            except BaseException as exc:
                sync_errors.append(exc)

        def run_enroll():
            try:
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )
                with order_lock:
                    events_order.append("enroll_finished")
            except BaseException as exc:
                enroll_errors.append(exc)

        t_sync = threading.Thread(target=run_sync)
        t_sync.start()
        self.assertTrue(sync_entered.wait(timeout=5.0))

        t_enroll = threading.Thread(target=run_enroll)
        t_enroll.start()

        # Wait deterministically until the gate shows transition is waiting
        deadline_spin = threading.Event()
        while not self.db.sync_gate.is_transition_active:
            deadline_spin.wait(0.005)

        # Now let embedding sync finish; enrollment must only proceed afterward
        allow_sync_finish.set()
        t_sync.join(timeout=5.0)
        t_enroll.join(timeout=5.0)

        self.assertEqual(sync_errors, [])
        self.assertEqual(enroll_errors, [])
        self.assertEqual(
            events_order,
            ["sync_response", "sync_finished", "enroll_response", "enroll_finished"],
        )
        self.assertEqual(self.db.load_device_config()["institute_id"], 2)
        self.assertEqual(self.db.read_active_embeddings("dlib-128d"), [])

    def test_enrollment_times_out_safely_while_metadata_sync_active(self) -> None:
        self._seed_initial_cursors()
        sync_entered = threading.Event()
        allow_sync_finish = threading.Event()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-a",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if "/device/students/changes" in url:
                sync_entered.set()
                self.assertTrue(allow_sync_finish.wait(timeout=5.0))
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            transition_timeout=0.05,
        )

        sync_errors: list[BaseException] = []
        t_sync = threading.Thread(target=lambda: meta_sync.sync())

        def run_sync():
            try:
                meta_sync.sync()
            except BaseException as exc:
                sync_errors.append(exc)

        t_sync = threading.Thread(target=run_sync)
        t_sync.start()
        self.assertTrue(sync_entered.wait(timeout=5.0))

        with self.assertRaises(DeviceEnrollmentSyncInProgressError):
            enrollment.enroll(
                institute_slug="inst-b",
                enrollment_code="CODE-B",
                device_identifier="kiosk-b",
                device_name="Kiosk B",
            )

        allow_sync_finish.set()
        t_sync.join(timeout=5.0)
        self.assertEqual(sync_errors, [])
        self.assertEqual(self.db.load_device_config()["institute_id"], 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))

    def test_enrollment_waits_for_attendance_upload_and_then_transitions_cleanly(self) -> None:
        self._seed_initial_cursors()
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-att-1",
        )
        upload_entered = threading.Event()
        allow_upload_finish = threading.Event()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-a",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 10,
                        "institute_id": 1,
                    },
                )
            if url.endswith("/device/attendance/batch"):
                upload_entered.set()
                self.assertTrue(allow_upload_finish.wait(timeout=5.0))
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "results": [
                            {
                                "client_event_id": "evt-att-1",
                                "student_id": 101,
                                "outcome": "CREATED",
                                "attendance_id": 9001,
                                "detail": "Recorded",
                            }
                        ],
                    },
                )
            if url.endswith("/devices/enroll"):
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "ACTIVE",
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        att_sync = AttendanceSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            transition_timeout=5.0,
        )

        upload_errors: list[BaseException] = []
        enroll_errors: list[BaseException] = []

        def run_upload():
            try:
                att_sync.sync_pending_attendance()
            except BaseException as exc:
                upload_errors.append(exc)

        def run_enroll():
            try:
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )
            except BaseException as exc:
                enroll_errors.append(exc)

        t_upload = threading.Thread(target=run_upload)
        t_upload.start()
        self.assertTrue(upload_entered.wait(timeout=5.0))

        t_enroll = threading.Thread(target=run_enroll)
        t_enroll.start()
        while not self.db.sync_gate.is_transition_active:
            threading.Event().wait(0.005)

        allow_upload_finish.set()
        t_upload.join(timeout=5.0)
        t_enroll.join(timeout=5.0)

        self.assertEqual(upload_errors, [])
        self.assertEqual(enroll_errors, [])
        self.assertEqual(self.db.load_device_config()["institute_id"], 2)
        self.assertEqual(self.db.get_pending_attendance(), [])

    def test_sync_operations_blocked_while_identity_transition_is_active(self) -> None:
        self._seed_initial_cursors()
        enroll_entered = threading.Event()
        allow_enroll_finish = threading.Event()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/devices/enroll"):
                enroll_entered.set()
                self.assertTrue(allow_enroll_finish.wait(timeout=5.0))
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "ACTIVE",
                    },
                )
            return _FakeResponse(500, {"detail": "should not be called"})

        transport = _CallbackTransport(handler)
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        att_sync = AttendanceSyncService(
            local_db=self.db, auth_service=auth, base_url="http://testserver/api/v1", transport=transport
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
        )

        enroll_errors: list[BaseException] = []

        def run_enroll():
            try:
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )
            except BaseException as exc:
                enroll_errors.append(exc)

        t_enroll = threading.Thread(target=run_enroll)
        t_enroll.start()
        self.assertTrue(enroll_entered.wait(timeout=5.0))

        with self.assertRaises(IdentityTransitionInProgressError):
            emb_sync.sync(model_version="dlib-128d")
        with self.assertRaises(IdentityTransitionInProgressError):
            emb_sync.sync_full_snapshot(model_version="dlib-128d")
        with self.assertRaises(IdentityTransitionInProgressError):
            emb_sync.sync_incremental(model_version="dlib-128d")
        with self.assertRaises(IdentityTransitionInProgressError):
            meta_sync.sync()
        with self.assertRaises(IdentityTransitionInProgressError):
            att_sync.sync_pending_attendance()

        allow_enroll_finish.set()
        t_enroll.join(timeout=5.0)
        self.assertEqual(enroll_errors, [])
        self.assertFalse(self.db.sync_gate.is_transition_active)

    def test_two_simultaneous_enrollment_attempts_reject_second(self) -> None:
        enroll_entered = threading.Event()
        allow_enroll_finish = threading.Event()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/devices/enroll"):
                enroll_entered.set()
                self.assertTrue(allow_enroll_finish.wait(timeout=5.0))
                return _FakeResponse(
                    201,
                    {
                        "id": 20,
                        "institute_id": 2,
                        "device_identifier": "kiosk-b",
                        "device_name": "Kiosk B",
                        "status": "ACTIVE",
                    },
                )
            return _FakeResponse(500, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )

        first_errors: list[BaseException] = []

        def run_first():
            try:
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )
            except BaseException as exc:
                first_errors.append(exc)

        t_first = threading.Thread(target=run_first)
        t_first.start()
        self.assertTrue(enroll_entered.wait(timeout=5.0))

        with self.assertRaises(DeviceEnrollmentSyncInProgressError):
            enrollment.enroll(
                institute_slug="inst-c",
                enrollment_code="CODE-C",
                device_identifier="kiosk-c",
                device_name="Kiosk C",
            )

        allow_enroll_finish.set()
        t_first.join(timeout=5.0)
        self.assertEqual(first_errors, [])
        self.assertEqual(self.db.load_device_config()["institute_id"], 2)

    def test_failed_transition_leaves_previous_identity_caches_and_gate_clean(self) -> None:
        self._seed_initial_cursors()
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-pending-keep",
        )

        def handler(method, url, json_body, headers, params):
            if url.endswith("/devices/enroll"):
                return _FakeResponse(409, {"detail": "Device identifier conflict"})
            return _FakeResponse(404, {"detail": "unexpected"})

        transport = _CallbackTransport(handler)
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )

        with self.assertRaises(DeviceEnrollmentConflictError):
            enrollment.enroll(
                institute_slug="inst-b",
                enrollment_code="CODE-B",
                device_identifier="kiosk-b",
                device_name="Kiosk B",
            )

        self.assertFalse(self.db.sync_gate.is_transition_active)
        self.assertEqual(self.db.load_device_config()["institute_id"], 1)
        self.assertEqual(len(self.db.read_active_embeddings("dlib-128d")), 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))
        self.assertEqual(len(self.db.get_pending_attendance()), 1)

        # Also test failure at save_device_config due to pending attendance
        def handler_201(method, url, json_body, headers, params):
            return _FakeResponse(
                201,
                {
                    "id": 20,
                    "institute_id": 2,
                    "device_identifier": "kiosk-b",
                    "device_name": "Kiosk B",
                    "status": "ACTIVE",
                },
            )

        enrollment_2 = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=_CallbackTransport(handler_201),
        )
        with self.assertRaises(PendingAttendanceBlockingTransitionError):
            enrollment_2.enroll(
                institute_slug="inst-b",
                enrollment_code="CODE-B",
                device_identifier="kiosk-b",
                device_name="Kiosk B",
            )

        self.assertFalse(self.db.sync_gate.is_transition_active)
        self.assertEqual(self.db.load_device_config()["institute_id"], 1)
        self.assertEqual(len(self.db.read_active_embeddings("dlib-128d")), 1)
        self.assertIsNotNone(self.db.get_student_metadata(101))
        self.assertEqual(len(self.db.get_pending_attendance()), 1)


if __name__ == "__main__":
    unittest.main()
