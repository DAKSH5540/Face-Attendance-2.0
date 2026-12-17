import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np
import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_APP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from services.attendance_sync_service import AttendanceSyncService
from services.camera_service import CameraService
from services.credential_store import MockCredentialStore
from services.device_auth_service import DeviceAuthService
from services.device_coordinator import (
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import (
    DeviceEnrollmentService,
    DeviceEnrollmentSyncInProgressError,
)
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase
from services.local_recognition_service import LocalRecognitionService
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


class _DummyCamera(CameraService):
    def __init__(self) -> None:
        super().__init__()
        self._opened = False

    def is_opened(self) -> bool:
        return self._opened

    def release(self) -> None:
        self._opened = False


def _unit_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=128).astype(np.float64)
    vec /= np.linalg.norm(vec)
    return vec.tolist()


class StartupIdentityConcurrencyTests(unittest.TestCase):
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

    def _seed_institute_a_caches(self) -> None:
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

    def _build_stack(self, transport, *, transition_timeout: float = 5.0):
        auth = DeviceAuthService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        emb_sync = EmbeddingSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        meta_sync = StudentMetadataSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        att_sync = AttendanceSyncService(
            local_db=self.db,
            auth_service=auth,
            base_url="http://testserver/api/v1",
            transport=transport,
        )
        rec = LocalRecognitionService(local_db=self.db)
        cam = _DummyCamera()
        coordinator = DeviceCoordinator(
            local_db=self.db,
            auth_service=auth,
            embedding_sync_service=emb_sync,
            attendance_sync_service=att_sync,
            recognition_service=rec,
            camera_service=cam,
            student_metadata_sync_service=meta_sync,
        )
        enrollment = DeviceEnrollmentService(
            local_db=self.db,
            credential_store=self.cred_store,
            base_url="http://testserver/api/v1",
            transport=transport,
            auth_service=auth,
            recognition_service=rec,
            coordinator=coordinator,
            transition_timeout=transition_timeout,
        )
        return auth, emb_sync, meta_sync, att_sync, rec, coordinator, enrollment

    def test_01_startup_starts_first_enrollment_waits_until_startup_completes(self) -> None:
        self._seed_institute_a_caches()
        startup_in_me = threading.Event()
        allow_me_finish = threading.Event()
        order: list[str] = []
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
            if url.endswith("/device/me"):
                startup_in_me.set()
                self.assertTrue(allow_me_finish.wait(timeout=5.0))
                return _FakeResponse(200, {"device_id": 10, "institute_id": 1, "device_identifier": "kiosk-a", "status": "ACTIVE", "credential_version": 1})
            if "/device/embeddings/changes" in url:
                inst = 1 if headers["Authorization"] == "Bearer jwt-inst-a" else 2
                return _FakeResponse(
                    200,
                    {
                        "institute_id": inst,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1 if inst == 1 else 10,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                inst = 1 if headers["Authorization"] == "Bearer jwt-inst-a" else 2
                return _FakeResponse(
                    200,
                    {
                        "institute_id": inst,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1 if inst == 1 else 10,
                        "has_more": False,
                    },
                )
            if url.endswith("/devices/enroll"):
                with order_lock:
                    order.append("enroll_http")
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

        _, _, _, _, rec, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        startup_errors: list[BaseException] = []
        enroll_errors: list[BaseException] = []

        def run_startup():
            try:
                coordinator.startup()
                with order_lock:
                    order.append("startup_done")
            except BaseException as exc:
                startup_errors.append(exc)

        def run_enroll():
            try:
                enrollment.enroll(
                    institute_slug="inst-b",
                    enrollment_code="CODE-B",
                    device_identifier="kiosk-b",
                    device_name="Kiosk B",
                )
                with order_lock:
                    order.append("enroll_done")
            except BaseException as exc:
                enroll_errors.append(exc)

        t_start = threading.Thread(target=run_startup)
        t_start.start()
        self.assertTrue(startup_in_me.wait(timeout=5.0))

        t_enroll = threading.Thread(target=run_enroll)
        t_enroll.start()
        while not self.db.sync_gate.is_transition_active:
            threading.Event().wait(0.005)

        allow_me_finish.set()
        t_start.join(timeout=5.0)
        t_enroll.join(timeout=5.0)

        self.assertEqual(startup_errors, [])
        self.assertEqual(enroll_errors, [])
        self.assertEqual(order, ["startup_done", "enroll_http", "enroll_done"])
        self.assertEqual(self.db.load_device_config()["institute_id"], 2)
        self.assertFalse(coordinator.get_status().ready)
        self.assertEqual(rec.cached_count, 0)

    def test_02_enrollment_starts_first_startup_rejected_without_authenticating_old_identity(self) -> None:
        self._seed_institute_a_caches()
        enroll_entered = threading.Event()
        allow_enroll_finish = threading.Event()
        auth_called = threading.Event()

        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                auth_called.set()
                return _FakeResponse(500, {"detail": "should not authenticate"})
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
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        enroll_errors: list[BaseException] = []

        t_enroll = threading.Thread(
            target=lambda: enroll_errors.append(
                None
            )
        )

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
            coordinator.startup()
        self.assertFalse(auth_called.is_set())

        allow_enroll_finish.set()
        t_enroll.join(timeout=5.0)
        self.assertEqual(enroll_errors, [])
        self.assertFalse(coordinator.get_status().ready)

    def test_03_startup_cannot_publish_readiness_after_identity_change(self) -> None:
        self._seed_institute_a_caches()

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
            if url.endswith("/device/me"):
                return _FakeResponse(200, {"device_id": 10, "institute_id": 1, "device_identifier": "kiosk-a", "status": "ACTIVE", "credential_version": 1})
            if "/device/embeddings/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                # Simulate an identity invalidation / transition occurring before readiness publication
                coordinator.invalidate_for_identity_change()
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

        _, _, _, _, rec, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        with self.assertRaises(CoordinatorSecurityError) as ctx:
            coordinator.startup()
        self.assertEqual(ctx.exception.reason, "IDENTITY_CHANGED")
        status = coordinator.get_status()
        self.assertFalse(status.ready)
        self.assertFalse(status.server_authorized)
        self.assertEqual(rec.cached_count, 0)

    def test_04_startup_failure_releases_shared_gate(self) -> None:
        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                return _FakeResponse(401, {"detail": "Invalid credentials"})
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

        _, _, _, _, _, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        with self.assertRaises(CoordinatorSecurityError):
            coordinator.startup()

        self.assertEqual(self.db.sync_gate.active_sync_count, 0)
        res = enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        self.assertEqual(res["institute_id"], 2)

    def test_05_enrollment_timeout_while_startup_active_leaves_previous_identity_intact(self) -> None:
        self._seed_institute_a_caches()
        startup_in_me = threading.Event()
        allow_me_finish = threading.Event()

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
            if url.endswith("/device/me"):
                startup_in_me.set()
                self.assertTrue(allow_me_finish.wait(timeout=5.0))
                return _FakeResponse(200, {"device_id": 10, "institute_id": 1, "device_identifier": "kiosk-a", "status": "ACTIVE", "credential_version": 1})
            if "/device/embeddings/changes" in url or "/device/students/changes" in url:
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, _, _, _, _, coordinator, enrollment = self._build_stack(
            _CallbackTransport(handler), transition_timeout=0.05
        )
        startup_errors: list[BaseException] = []
        t_start = threading.Thread(
            target=lambda: startup_errors.extend(
                [e] if (e := _run_capture(coordinator.startup)) is not None else []
            )
        )
        t_start.start()
        self.assertTrue(startup_in_me.wait(timeout=5.0))

        with self.assertRaises(DeviceEnrollmentSyncInProgressError):
            enrollment.enroll(
                institute_slug="inst-b",
                enrollment_code="CODE-B",
                device_identifier="kiosk-b",
                device_name="Kiosk B",
            )

        allow_me_finish.set()
        t_start.join(timeout=5.0)
        self.assertEqual(startup_errors, [])
        self.assertEqual(self.db.load_device_config()["institute_id"], 1)
        self.assertFalse(self.db.sync_gate.is_transition_active)

    def test_06_07_08_reenrollment_requires_fresh_auth_rejects_old_jwt_and_clears_cache(self) -> None:
        self._seed_institute_a_caches()
        token_requests: list[dict] = []
        vec_b = _unit_vec(202)

        def handler(method, url, json_body, headers, params):
            if url.endswith("/device/auth/token"):
                token_requests.append(dict(json_body))
                if json_body["institute_slug"] == "inst-a":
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
                return _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-inst-b",
                        "token_type": "bearer",
                        "expires_in": 900,
                        "device_id": 20,
                        "institute_id": 2,
                    },
                )
            if url.endswith("/device/me"):
                if headers["Authorization"] == "Bearer jwt-inst-a":
                    return _FakeResponse(200, {"device_id": 10, "institute_id": 1, "device_identifier": "kiosk-a", "status": "ACTIVE", "credential_version": 1})
                self.assertEqual(headers["Authorization"], "Bearer jwt-inst-b")
                return _FakeResponse(200, {"device_id": 20, "institute_id": 2, "device_identifier": "kiosk-b", "status": "ACTIVE", "credential_version": 1})
            if "/device/embeddings/changes" in url:
                inst = 1 if headers["Authorization"] == "Bearer jwt-inst-a" else 2
                return _FakeResponse(
                    200,
                    {
                        "institute_id": inst,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1 if inst == 1 else 10,
                        "has_more": False,
                    },
                )
            if "/device/students/changes" in url:
                inst = 1 if headers["Authorization"] == "Bearer jwt-inst-a" else 2
                return _FakeResponse(
                    200,
                    {
                        "institute_id": inst,
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1 if inst == 1 else 10,
                        "has_more": False,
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
            if "/device/embeddings/snapshot" in url:
                self.assertEqual(headers["Authorization"], "Bearer jwt-inst-b")
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 10,
                        "items": [
                            {
                                "student_id": 202,
                                "embedding_id": 2002,
                                "model_version": "dlib-128d",
                                "embedding": json.dumps(vec_b),
                            }
                        ],
                        "next_cursor": None,
                        "has_more": False,
                    },
                )
            if "/device/students/snapshot" in url:
                self.assertEqual(headers["Authorization"], "Bearer jwt-inst-b")
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 2,
                        "snapshot_cursor": 10,
                        "items": [],
                        "next_cursor": None,
                        "has_more": False,
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        auth, _, _, _, rec, coordinator, enrollment = self._build_stack(_CallbackTransport(handler))
        coordinator.startup()
        self.assertEqual(rec.cached_count, 1)
        self.assertEqual(auth._access_token, "jwt-inst-a")

        enrollment.enroll(
            institute_slug="inst-b",
            enrollment_code="CODE-B",
            device_identifier="kiosk-b",
            device_name="Kiosk B",
        )
        # Immediately after transition: JWT cleared, recognition cache cleared
        self.assertIsNone(auth._access_token)
        self.assertEqual(rec.cached_count, 0)

        enrollment.store_provisioned_secret(
            institute_slug="inst-b",
            device_identifier="kiosk-b",
            device_secret="secret-b",
        )
        # Re-startup must exchange a fresh JWT for inst-b (never reusing jwt-inst-a)
        coordinator.startup()
        self.assertEqual(auth._access_token, "jwt-inst-b")
        self.assertEqual(len(token_requests), 2)
        self.assertEqual(token_requests[1]["institute_slug"], "inst-b")
        self.assertEqual(rec.cached_count, 1)

    def test_09_multiple_normal_sync_sessions_run_concurrently(self) -> None:
        self._seed_institute_a_caches()
        self.db.enqueue_attendance(
            student_id=101,
            confidence_score=0.95,
            device_event_time_utc="2026-12-10T10:05:00Z",
            client_event_id="evt-conc-1",
        )
        both_in_flight = threading.Barrier(2, timeout=5.0)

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
                both_in_flight.wait()
                return _FakeResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "resync_required": False,
                        "changes": [],
                        "next_cursor": 1,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/attendance/batch"):
                both_in_flight.wait()
                return _FakeResponse(
                    200,
                    {
                        "device_id": 10,
                        "institute_id": 1,
                        "results": [
                            {
                                "client_event_id": "evt-conc-1",
                                "student_id": 101,
                                "outcome": "CREATED",
                                "attendance_id": 9001,
                                "detail": "Recorded",
                            }
                        ],
                    },
                )
            return _FakeResponse(404, {"detail": "unexpected"})

        _, emb_sync, _, att_sync, _, _, _ = self._build_stack(_CallbackTransport(handler))
        errors: list[BaseException] = []

        t1 = threading.Thread(
            target=lambda: errors.extend(
                [e] if (e := _run_capture(lambda: emb_sync.sync(model_version="dlib-128d"))) is not None else []
            )
        )
        t2 = threading.Thread(
            target=lambda: errors.extend(
                [e] if (e := _run_capture(att_sync.sync_pending_attendance)) is not None else []
            )
        )
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(errors, [])

    def test_10_existing_offline_startup_behavior_remains_functional(self) -> None:
        from datetime import datetime, timezone

        self._seed_institute_a_caches()
        self.db.record_device_authorization(
            authorized_at_utc=datetime.now(timezone.utc).isoformat()
        )

        def handler(method, url, json_body, headers, params):
            raise requests.ConnectionError("Offline")

        _, _, _, _, rec, coordinator, _ = self._build_stack(_CallbackTransport(handler))
        status = coordinator.startup()
        self.assertTrue(status.ready)
        self.assertTrue(status.offline_mode)
        self.assertFalse(status.server_authorized)
        self.assertEqual(rec.cached_count, 1)
        self.assertEqual(self.db.sync_gate.active_sync_count, 0)


def _run_capture(fn):
    try:
        fn()
        return None
    except BaseException as exc:
        return exc


if __name__ == "__main__":
    unittest.main()
