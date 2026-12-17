import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"

if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

try:
    import numpy as np
    from services.local_db import LocalDatabase
    from services.local_recognition_service import (
        DeviceNotReadyError,
        InvalidModelVersionError,
        LocalRecognitionService,
        MalformedEmbeddingError,
    )
except ImportError as exc:
    np = None  # type: ignore[assignment]
    LocalDatabase = None  # type: ignore[assignment,misc]
    DeviceNotReadyError = Exception  # type: ignore[assignment,misc]
    InvalidModelVersionError = Exception  # type: ignore[assignment,misc]
    LocalRecognitionService = None  # type: ignore[assignment,misc]
    MalformedEmbeddingError = Exception  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None


class FakeMonotonicClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeUtcClock:
    def __init__(self, dt: datetime) -> None:
        self.now = dt

    def __call__(self) -> datetime:
        return self.now


class TestPhaseE52c2LocalRecognition(unittest.TestCase):
    def setUp(self):
        if _IMPORT_ERROR is not None:
            self.skipTest(
                f"Desktop AI dependencies not installed in active environment: {_IMPORT_ERROR}"
            )
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "recog_test.db"
        self.enc_key = os.urandom(32)
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=self.enc_key)
        self.local_db.initialize()
        self.mono_clock = FakeMonotonicClock(1000.0)
        self.utc_clock = FakeUtcClock(datetime(2026, 12, 11, 7, 30, 0, tzinfo=timezone.utc))

    def tearDown(self):
        self.tmpdir.cleanup()

    def _seed_device(self, *, status: str = "ACTIVE", model_version: str = "dlib-128d") -> None:
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="cam-01",
            device_name="Gate Cam",
            timezone_name="Asia/Kolkata",
            model_version=model_version,
            device_status=status,
        )

    def _vec(self, base: float) -> list[float]:
        return [round(base + i * 0.001, 5) for i in range(128)]

    def _seed_embeddings(self, items: list[tuple[int, int, list[float]]], cursor: int = 10) -> None:
        changes = [
            {
                "change_id": idx + 1,
                "change_type": "UPSERT",
                "student_id": sid,
                "model_version": "dlib-128d",
                "embedding_id": eid,
                "embedding": json.dumps(vec),
            }
            for idx, (sid, eid, vec) in enumerate(items)
        ]
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d", changes, next_cursor=max(cursor, len(changes))
        )

    def test_01_02_successful_cache_load_and_aes_gcm_decryption(self):
        self._seed_device()
        v1 = self._vec(0.1)
        v2 = self._vec(0.5)
        self._seed_embeddings([(101, 1, v1), (102, 2, v2)], cursor=42)

        svc = LocalRecognitionService(local_db=self.local_db)
        count = svc.reload_embeddings()
        self.assertEqual(count, 2)
        self.assertEqual(svc.cached_count, 2)
        self.assertEqual(svc.cached_cursor, 42)

    def test_03_missing_device_config_rejected(self):
        svc = LocalRecognitionService(local_db=self.local_db)
        with self.assertRaises(DeviceNotReadyError):
            svc.reload_embeddings()

    def test_04_inactive_or_suspended_device_rejected(self):
        self._seed_device(status="SUSPENDED")
        svc = LocalRecognitionService(local_db=self.local_db)
        with self.assertRaises(DeviceNotReadyError):
            svc.reload_embeddings()

    def test_05_invalid_model_version_rejected(self):
        with self.assertRaises(InvalidModelVersionError):
            LocalRecognitionService(local_db=self.local_db, model_version="arcface-512d")

        self._seed_device(model_version="arcface-512d")
        svc = LocalRecognitionService(local_db=self.local_db, model_version="dlib-128d")
        with self.assertRaises(InvalidModelVersionError):
            svc.reload_embeddings()

    def test_06_07_malformed_dimensions_and_nan_inf_rejected(self):
        self._seed_device()
        svc = LocalRecognitionService(local_db=self.local_db)

        # Malformed live embedding dimensions
        with self.assertRaises(MalformedEmbeddingError):
            svc.recognize_embedding([0.1] * 64)

        # NaN / Inf live embedding
        with self.assertRaises(MalformedEmbeddingError):
            svc.recognize_embedding([float("nan")] + [0.1] * 127)
        with self.assertRaises(MalformedEmbeddingError):
            svc.recognize_embedding([float("inf")] + [0.1] * 127)

        # Malformed stored embedding (wrong dimension)
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 101,
                    "model_version": "dlib-128d",
                    "embedding_id": 1,
                    "embedding": json.dumps([0.1] * 10),
                }
            ],
            next_cursor=1,
        )
        with self.assertRaises(MalformedEmbeddingError):
            svc.reload_embeddings()

    def test_08_09_10_11_distance_threshold_boundary_and_matching(self):
        self._seed_device()
        self._seed_embeddings([(101, 1, self._vec(0.1)), (102, 2, self._vec(0.9))], cursor=5)

        # 0.499 -> accepted
        svc_below = LocalRecognitionService(
            local_db=self.local_db,
            distance_fn=lambda stored, live: np.array([0.499 if stored[0][0] < 0.5 else 0.85]),
        )
        svc_below.reload_embeddings()
        res_ok = svc_below.recognize_embedding(self._vec(0.1))
        self.assertTrue(res_ok.recognized)
        self.assertEqual(res_ok.student_id, 101)
        self.assertAlmostEqual(res_ok.distance, 0.499)

        # Exactly 0.50 -> rejected
        svc_exact = LocalRecognitionService(
            local_db=self.local_db,
            distance_fn=lambda stored, live: np.array([0.50]),
        )
        svc_exact.reload_embeddings()
        res_exact = svc_exact.recognize_embedding(self._vec(0.1))
        self.assertFalse(res_exact.recognized)
        self.assertEqual(res_exact.message, "Unknown Person")

        # Above 0.50 -> rejected
        svc_above = LocalRecognitionService(
            local_db=self.local_db,
            distance_fn=lambda stored, live: np.array([0.55]),
        )
        svc_above.reload_embeddings()
        res_above = svc_above.recognize_embedding(self._vec(0.1))
        self.assertFalse(res_above.recognized)
        self.assertEqual(res_above.message, "Unknown Person")

        # Real face_recognition.face_distance match with identical vector -> distance 0.0
        svc_real = LocalRecognitionService(local_db=self.local_db)
        svc_real.reload_embeddings()
        res_real = svc_real.recognize_embedding(self._vec(0.9))
        self.assertTrue(res_real.recognized)
        self.assertEqual(res_real.student_id, 102)
        self.assertLess(res_real.distance, 1e-6)

    def test_12_13_empty_cache_and_unknown_face_do_not_create_attendance(self):
        self._seed_device()
        svc = LocalRecognitionService(
            local_db=self.local_db,
            monotonic_clock=self.mono_clock,
            utc_clock=self.utc_clock,
        )
        svc.reload_embeddings()
        self.assertEqual(svc.cached_count, 0)

        res = svc.recognize_and_enqueue(self._vec(0.2))
        self.assertFalse(res.recognized)
        self.assertFalse(res.enqueued)
        self.assertEqual(res.message, "Unknown Person")
        self.assertEqual(self.local_db.get_pending_attendance(), [])

    def test_14_15_16_17_successful_recognition_creates_utc_uuid4_queue_event(self):
        self._seed_device()
        target_vec = self._vec(0.25)
        self._seed_embeddings([(201, 10, target_vec)], cursor=3)

        svc = LocalRecognitionService(
            local_db=self.local_db,
            monotonic_clock=self.mono_clock,
            utc_clock=self.utc_clock,
        )
        svc.reload_embeddings()

        cap = svc.recognize_and_enqueue(target_vec)
        self.assertTrue(cap.recognized)
        self.assertTrue(cap.enqueued)
        self.assertFalse(cap.cooldown_active)
        self.assertEqual(cap.student_id, 201)
        self.assertIsNone(cap.confidence_score)

        # Validate UUID4
        parsed_uuid = uuid.UUID(cap.client_event_id)
        self.assertEqual(parsed_uuid.version, 4)

        # Validate timezone-aware UTC timestamp
        parsed_dt = datetime.fromisoformat(cap.device_event_time_utc)
        self.assertIsNotNone(parsed_dt.tzinfo)
        self.assertEqual(parsed_dt.utcoffset().total_seconds(), 0)

        pending = self.local_db.get_pending_attendance()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["client_event_id"], cap.client_event_id)
        self.assertEqual(pending[0]["student_id"], 201)
        self.assertIsNone(pending[0]["confidence_score"])

    def test_18_19_20_cooldown_per_student_and_expiry(self):
        self._seed_device()
        v1 = self._vec(0.1)
        v2 = self._vec(0.8)
        self._seed_embeddings([(101, 1, v1), (102, 2, v2)], cursor=5)

        svc = LocalRecognitionService(
            local_db=self.local_db,
            cooldown_seconds=30.0,
            monotonic_clock=self.mono_clock,
            utc_clock=self.utc_clock,
        )
        svc.reload_embeddings()

        # First recognition for student 101 -> enqueued
        r1 = svc.recognize_and_enqueue(v1)
        self.assertTrue(r1.enqueued)

        # Immediate repeat for student 101 -> blocked by cooldown
        self.mono_clock.advance(10.0)
        r2 = svc.recognize_and_enqueue(v1)
        self.assertTrue(r2.recognized)
        self.assertFalse(r2.enqueued)
        self.assertTrue(r2.cooldown_active)

        # Different student 102 -> independent cooldown, enqueued immediately
        r3 = svc.recognize_and_enqueue(v2)
        self.assertTrue(r3.enqueued)
        self.assertFalse(r3.cooldown_active)

        # Advance past 30s total since r1 -> student 101 allowed again
        self.mono_clock.advance(21.0)
        r4 = svc.recognize_and_enqueue(v1)
        self.assertTrue(r4.enqueued)
        self.assertFalse(r4.cooldown_active)

        self.assertEqual(len(self.local_db.get_pending_attendance()), 3)

    def test_21_22_23_reload_atomic_failure_preservation_and_delete_tombstone(self):
        self._seed_device()
        v1 = self._vec(0.1)
        v2 = self._vec(0.6)
        self._seed_embeddings([(101, 1, v1), (102, 2, v2)], cursor=5)

        svc = LocalRecognitionService(local_db=self.local_db)
        self.assertEqual(svc.reload_embeddings(), 2)

        # Simulate failed reload (device suspended) -> old cache preserved
        self.local_db.update_device_status("SUSPENDED")
        with self.assertRaises(DeviceNotReadyError):
            svc.reload_embeddings()
        self.assertEqual(svc.cached_count, 2)
        self.assertTrue(svc.recognize_embedding(v1).recognized)

        # Reactivate and apply DELETE tombstone for student 101
        self.local_db.update_device_status("ACTIVE")
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 6,
                    "change_type": "DELETE",
                    "student_id": 101,
                    "model_version": "dlib-128d",
                }
            ],
            next_cursor=6,
        )
        self.assertEqual(svc.reload_embeddings(), 1)
        self.assertEqual(svc.cached_cursor, 6)
        self.assertFalse(svc.recognize_embedding(v1).recognized)
        self.assertTrue(svc.recognize_embedding(v2).recognized)

    def test_24_cache_remains_usable_while_reload_is_preparing(self):
        self._seed_device()
        v1 = self._vec(0.1)
        self._seed_embeddings([(101, 1, v1)], cursor=1)

        svc = LocalRecognitionService(local_db=self.local_db)
        svc.reload_embeddings()

        entered = threading.Event()
        release = threading.Event()
        orig_read = self.local_db.read_active_embeddings

        def slow_read(model_version: str):
            entered.set()
            release.wait(timeout=5.0)
            return orig_read(model_version)

        self.local_db.read_active_embeddings = slow_read  # type: ignore[method-assign]
        t = threading.Thread(target=svc.reload_embeddings)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0))

        # Recognition must not block on slow SQLite reload
        res = svc.recognize_embedding(v1)
        self.assertTrue(res.recognized)
        self.assertEqual(res.student_id, 101)

        release.set()
        t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
