import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_ROOT) not in sys.path:
    sys.path.insert(0, str(DESKTOP_ROOT))

from services.local_db import LocalDatabase  # noqa: E402


class TestPhaseE52b2aLocalSyncHelpers(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "local_sync_test.db"
        self.encryption_key = os.urandom(32)
        self.db = LocalDatabase(db_path=self.db_path, encryption_key=self.encryption_key)
        self.db.initialize()
        self.model_version = "dlib_v1"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _sample_embedding(self, base: float = 0.1) -> str:
        return json.dumps([round(base + i * 0.001, 4) for i in range(128)])

    def test_upsert_stores_encrypted_embedding_and_advances_cursor(self):
        emb_str = self._sample_embedding(0.25)
        changes = [
            {
                "change_id": 10,
                "change_type": "UPSERT",
                "student_id": 101,
                "model_version": self.model_version,
                "embedding_id": 5001,
                "embedding": emb_str,
            }
        ]

        self.db.apply_embedding_changes_atomically(self.model_version, changes, next_cursor=10)

        active = self.db.read_active_embeddings(self.model_version)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["student_id"], 101)
        self.assertEqual(active[0]["embedding_id"], 5001)
        self.assertEqual(active[0]["embedding"], emb_str)

        # Raw SQLite row must not contain plaintext embedding
        conn = sqlite3.connect(self.db_path)
        try:
            raw_blob = conn.execute(
                "SELECT encrypted_embedding FROM active_embeddings WHERE student_id = 101"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIsInstance(raw_blob, bytes)
        self.assertNotIn(b"0.25", raw_blob)

        sync_state = self.db.get_sync_state(self.model_version)
        self.assertIsNotNone(sync_state)
        self.assertEqual(sync_state["last_cursor"], 10)

    def test_delete_tombstone_removes_active_embedding(self):
        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 201,
                    "model_version": self.model_version,
                    "embedding_id": 11,
                    "embedding": self._sample_embedding(0.1),
                },
                {
                    "change_id": 2,
                    "change_type": "UPSERT",
                    "student_id": 202,
                    "model_version": self.model_version,
                    "embedding_id": 12,
                    "embedding": self._sample_embedding(0.2),
                },
            ],
            next_cursor=2,
        )

        # Delete student 201 and also tolerate a delete for a non-existent student 999
        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 5,
                    "change_type": "DELETE",
                    "student_id": 201,
                    "model_version": self.model_version,
                    "embedding_id": None,
                    "embedding": None,
                },
                {
                    "change_id": 6,
                    "change_type": "DELETE",
                    "student_id": 999,
                    "model_version": self.model_version,
                    "embedding_id": None,
                    "embedding": None,
                },
            ],
            next_cursor=6,
        )

        active = self.db.read_active_embeddings(self.model_version)
        self.assertEqual([item["student_id"] for item in active], [202])
        self.assertEqual(self.db.get_sync_state(self.model_version)["last_cursor"], 6)

    def test_atomic_multi_change_page_upsert_and_delete(self):
        emb_1 = self._sample_embedding(0.3)
        emb_2_updated = self._sample_embedding(0.7)

        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 100,
                    "change_type": "UPSERT",
                    "student_id": 1,
                    "model_version": self.model_version,
                    "embedding_id": 1001,
                    "embedding": emb_1,
                },
                {
                    "change_id": 101,
                    "change_type": "UPSERT",
                    "student_id": 2,
                    "model_version": self.model_version,
                    "embedding_id": 1002,
                    "embedding": self._sample_embedding(0.4),
                },
            ],
            next_cursor=101,
        )

        # Page with UPSERT (overwrite student 2), UPSERT (new student 3), DELETE (student 1)
        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 105,
                    "change_type": "UPSERT",
                    "student_id": 2,
                    "model_version": self.model_version,
                    "embedding_id": 1003,
                    "embedding": emb_2_updated,
                },
                {
                    "change_id": 106,
                    "change_type": "DELETE",
                    "student_id": 1,
                    "model_version": self.model_version,
                    "embedding_id": None,
                    "embedding": None,
                },
                {
                    "change_id": 107,
                    "change_type": "UPSERT",
                    "student_id": 3,
                    "model_version": self.model_version,
                    "embedding_id": 1004,
                    "embedding": self._sample_embedding(0.9),
                },
            ],
            next_cursor=107,
        )

        active = {row["student_id"]: row for row in self.db.read_active_embeddings(self.model_version)}
        self.assertEqual(set(active.keys()), {2, 3})
        self.assertEqual(active[2]["embedding_id"], 1003)
        self.assertEqual(active[2]["embedding"], emb_2_updated)
        self.assertEqual(self.db.get_sync_state(self.model_version)["last_cursor"], 107)

    def test_mid_page_invalid_change_rolls_back_and_preserves_cursor(self):
        initial_emb = self._sample_embedding(0.11)
        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 10,
                    "change_type": "UPSERT",
                    "student_id": 10,
                    "model_version": self.model_version,
                    "embedding_id": 50,
                    "embedding": initial_emb,
                }
            ],
            next_cursor=10,
        )

        # Second change is invalid (missing embedding for UPSERT) -> entire page must roll back
        bad_page = [
            {
                "change_id": 11,
                "change_type": "UPSERT",
                "student_id": 11,
                "model_version": self.model_version,
                "embedding_id": 51,
                "embedding": self._sample_embedding(0.22),
            },
            {
                "change_id": 12,
                "change_type": "UPSERT",
                "student_id": 10,
                "model_version": self.model_version,
                "embedding_id": 52,
                "embedding": "",
            },
        ]

        with self.assertRaises(ValueError):
            self.db.apply_embedding_changes_atomically(self.model_version, bad_page, next_cursor=12)

        active = {row["student_id"]: row for row in self.db.read_active_embeddings(self.model_version)}
        self.assertEqual(set(active.keys()), {10})
        self.assertEqual(active[10]["embedding"], initial_emb)
        self.assertEqual(self.db.get_sync_state(self.model_version)["last_cursor"], 10)

    def test_cursor_cannot_move_backwards(self):
        self.db.apply_embedding_changes_atomically(
            self.model_version,
            [
                {
                    "change_id": 25,
                    "change_type": "UPSERT",
                    "student_id": 1,
                    "model_version": self.model_version,
                    "embedding_id": 1,
                    "embedding": self._sample_embedding(0.5),
                }
            ],
            next_cursor=25,
        )

        with self.assertRaises(ValueError):
            self.db.apply_embedding_changes_atomically(self.model_version, [], next_cursor=20)

        self.assertEqual(self.db.get_sync_state(self.model_version)["last_cursor"], 25)

    def test_mismatched_model_version_rejected_and_rolled_back(self):
        with self.assertRaises(ValueError):
            self.db.apply_embedding_changes_atomically(
                self.model_version,
                [
                    {
                        "change_id": 1,
                        "change_type": "UPSERT",
                        "student_id": 1,
                        "model_version": self.model_version,
                        "embedding_id": 1,
                        "embedding": self._sample_embedding(0.1),
                    },
                    {
                        "change_id": 2,
                        "change_type": "UPSERT",
                        "student_id": 2,
                        "model_version": "other_model_v2",
                        "embedding_id": 2,
                        "embedding": self._sample_embedding(0.2),
                    },
                ],
                next_cursor=2,
            )

        self.assertEqual(self.db.read_active_embeddings(self.model_version), [])
        self.assertIsNone(self.db.get_sync_state(self.model_version))

    def test_non_ascending_change_id_rejected(self):
        with self.assertRaises(ValueError):
            self.db.apply_embedding_changes_atomically(
                self.model_version,
                [
                    {
                        "change_id": 5,
                        "change_type": "DELETE",
                        "student_id": 1,
                        "model_version": self.model_version,
                    },
                    {
                        "change_id": 4,
                        "change_type": "DELETE",
                        "student_id": 2,
                        "model_version": self.model_version,
                    },
                ],
                next_cursor=5,
            )
        self.assertIsNone(self.db.get_sync_state(self.model_version))

    def test_update_device_status_preserves_config_and_updates_timestamp(self):
        self.db.save_device_config(
            institute_slug="lpu",
            institute_id=7,
            device_id=42,
            device_identifier="dev-gate-1",
            device_name="Gate Camera 1",
            timezone_name="Asia/Kolkata",
            model_version="dlib_v1",
            device_status="PENDING",
            last_sync_at="2026-12-10T10:00:00+00:00",
        )

        self.db.update_device_status("ACTIVE", last_sync_at="2026-12-11T12:00:00+00:00")

        cfg = self.db.load_device_config()
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["institute_slug"], "lpu")
        self.assertEqual(cfg["device_id"], 42)
        self.assertEqual(cfg["institute_id"], 7)
        self.assertEqual(cfg["device_identifier"], "dev-gate-1")
        self.assertEqual(cfg["device_name"], "Gate Camera 1")
        self.assertEqual(cfg["timezone"], "Asia/Kolkata")
        self.assertEqual(cfg["model_version"], "dlib_v1")
        self.assertEqual(cfg["device_status"], "ACTIVE")
        self.assertEqual(cfg["last_sync_at"], "2026-12-11T12:00:00+00:00")

    def test_update_device_status_with_none_last_sync_at_preserves_existing_timestamp(self):
        self.db.save_device_config(
            institute_slug="lpu",
            institute_id=7,
            device_id=42,
            device_identifier="dev-gate-1",
            device_name="Gate Camera 1",
            timezone_name="Asia/Kolkata",
            model_version="dlib_v1",
            device_status="ACTIVE",
            last_sync_at="2026-12-10T10:00:00+00:00",
        )

        self.db.update_device_status("SUSPENDED", last_sync_at=None)

        cfg = self.db.load_device_config()
        self.assertEqual(cfg["device_status"], "SUSPENDED")
        self.assertEqual(cfg["last_sync_at"], "2026-12-10T10:00:00+00:00")

    def test_update_device_status_uninitialized_raises_error(self):
        with self.assertRaises(RuntimeError):
            self.db.update_device_status("ACTIVE")


if __name__ == "__main__":
    unittest.main()
