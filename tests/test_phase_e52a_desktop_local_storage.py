import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.credential_store import (
    CredentialStoreUnavailableError,
    MockCredentialStore,
    OSCredentialStore,
)
from services.local_db import LocalDatabase


class PhaseE52aDesktopLocalStorageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "subdir" / "local_state.db"
        self.cred_store = MockCredentialStore()
        self.slug = "alpha-inst"
        self.dev_id = "GATE-01"
        self.db_key = self.cred_store.get_or_create_db_key(self.slug, self.dev_id)
        self.local_db = LocalDatabase(self.db_path, self.db_key)
        self.local_db.initialize()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_01_credential_store_round_trip_and_unavailable_error(self):
        secret = "super-secret-device-token-123"
        self.cred_store.set_device_secret(self.slug, self.dev_id, secret)
        self.assertEqual(self.cred_store.get_device_secret(self.slug, self.dev_id), secret)

        # DB key is 256-bit (32 bytes) and stable across get_or_create calls
        self.assertEqual(len(self.db_key), 32)
        self.assertEqual(self.cred_store.get_or_create_db_key(self.slug, self.dev_id), self.db_key)

        self.cred_store.clear_device_credentials(self.slug, self.dev_id)
        self.assertIsNone(self.cred_store.get_device_secret(self.slug, self.dev_id))
        self.assertIsNone(self.cred_store.get_db_key(self.slug, self.dev_id))

        unavailable = MockCredentialStore(available=False)
        with self.assertRaises(CredentialStoreUnavailableError):
            unavailable.get_or_create_db_key(self.slug, self.dev_id)

        class _FailKeyring:
            pass

        with patch("services.credential_store.keyring.get_keyring", return_value=_FailKeyring()):
            with self.assertRaises(CredentialStoreUnavailableError):
                OSCredentialStore()

    def test_02_no_secret_or_encryption_key_in_sqlite_and_aes_gcm_tamper_rejected(self):
        secret = "device-secret-must-not-touch-sqlite"
        self.cred_store.set_device_secret(self.slug, self.dev_id, secret)

        self.local_db.save_device_config(
            institute_slug=self.slug,
            institute_id=1,
            device_id=10,
            device_identifier=self.dev_id,
            device_name="Main Gate",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.local_db.upsert_active_embedding(
            student_id=1,
            embedding_id=100,
            model_version="dlib-128d",
            embedding_str="[0.123, 0.456]",
            updated_at="2026-12-10T10:00:00+00:00",
        )

        # Decrypt succeeds
        rows = self.local_db.read_active_embeddings("dlib-128d")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["embedding"], "[0.123, 0.456]")

        # Raw SQLite file does not contain plaintext secret, encryption key, or plaintext embedding
        raw_bytes = self.db_path.read_bytes()
        self.assertNotIn(secret.encode("utf-8"), raw_bytes)
        self.assertNotIn(self.db_key, raw_bytes)
        self.assertNotIn(b"[0.123, 0.456]", raw_bytes)

        # Tampering with encrypted_embedding blob fails AES-GCM authentication tag verification
        conn = sqlite3.connect(str(self.db_path))
        try:
            blob = conn.execute(
                "SELECT encrypted_embedding FROM active_embeddings WHERE student_id = 1"
            ).fetchone()[0]
            tampered = bytearray(blob)
            tampered[-1] ^= 0xFF
            conn.execute(
                "UPDATE active_embeddings SET encrypted_embedding = ? WHERE student_id = 1",
                (bytes(tampered),),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(InvalidTag):
            self.local_db.read_active_embeddings("dlib-128d")

    def test_03_device_config_and_attendance_queue_durability_retry_and_uuid_uniqueness(self):
        self.local_db.save_device_config(
            institute_slug=self.slug,
            institute_id=1,
            device_id=10,
            device_identifier=self.dev_id,
            device_name="Main Gate",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        cfg = self.local_db.load_device_config()
        self.assertEqual(cfg["device_id"], 10)
        self.assertEqual(cfg["timezone"], "Asia/Kolkata")

        now = datetime.now(timezone.utc)
        evt1 = self.local_db.enqueue_attendance(
            student_id=1,
            device_event_time_utc=now.isoformat(),
            confidence_score=0.92,
        )
        evt2 = self.local_db.enqueue_attendance(
            student_id=2,
            device_event_time_utc=now.isoformat(),
            confidence_score=0.88,
        )

        # Duplicate UUID rejected
        with self.assertRaises(sqlite3.IntegrityError):
            self.local_db.enqueue_attendance(
                student_id=1,
                device_event_time_utc=now.isoformat(),
                client_event_id=evt1,
            )

        # Schedule retry in future -> excluded from pending until due
        future_retry = (now + timedelta(minutes=5)).isoformat()
        self.local_db.schedule_attendance_retry(evt1, future_retry, "NETWORK_ERROR")
        due_now = self.local_db.get_pending_attendance(now_utc=now.isoformat())
        self.assertEqual([r["client_event_id"] for r in due_now], [evt2])

        # Mark evt2 synced and evt1 terminal rejected
        self.local_db.mark_attendance_synced(evt2, "CREATED")
        self.local_db.mark_attendance_terminal_rejected(evt1, "INVALID_STUDENT")

        # Re-open DB to verify durability
        reopened = LocalDatabase(self.db_path, self.db_key)
        self.assertEqual(reopened.get_pending_attendance(now_utc=(now + timedelta(hours=1)).isoformat()), [])
        self.assertEqual(reopened.load_device_config()["device_identifier"], self.dev_id)

    def test_04_atomic_snapshot_replacement_and_rollback_on_failure(self):
        # Seed active embedding + initial cursor=10
        self.local_db.upsert_active_embedding(
            student_id=1,
            embedding_id=10,
            model_version="dlib-128d",
            embedding_str="[0.1]",
        )
        self.local_db.save_sync_cursor("dlib-128d", 10)

        # Stage new snapshot (student 2 only); active cache must remain [student 1] during staging
        self.local_db.upsert_staging_embedding(
            student_id=2,
            embedding_id=20,
            model_version="dlib-128d",
            embedding_str="[0.2]",
        )
        self.assertEqual(
            [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")],
            [1],
        )

        # Simulate failure mid-transaction -> active_embeddings & cursor=10 must roll back cleanly
        with patch.object(
            self.local_db,
            "_connect",
            wraps=self.local_db._connect,
        ):
            orig_tx = self.local_db._transaction

            class _FailingConn:
                def __init__(self, real_conn):
                    self._real = real_conn
                    self._calls = 0

                def execute(self, sql, params=()):
                    self._calls += 1
                    if "INSERT INTO sync_state" in sql:
                        raise sqlite3.OperationalError("simulated disk error")
                    return self._real.execute(sql, params)

            from contextlib import contextmanager

            @contextmanager
            def _failing_tx():
                with orig_tx() as real_conn:
                    yield _FailingConn(real_conn)

            with patch.object(self.local_db, "_transaction", _failing_tx):
                with self.assertRaises(sqlite3.OperationalError):
                    self.local_db.commit_snapshot_atomically("dlib-128d", 55)

        self.assertEqual(
            [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")],
            [1],
        )
        self.assertEqual(self.local_db.get_sync_state("dlib-128d")["last_cursor"], 10)

        # Now commit atomically -> active becomes [student 2], staging cleared, cursor=55
        self.local_db.commit_snapshot_atomically("dlib-128d", 55)
        self.assertEqual(
            [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")],
            [2],
        )
        self.assertEqual(self.local_db.get_sync_state("dlib-128d")["last_cursor"], 55)

    def test_05_integrity_check_wal_mode_and_file_permissions(self):
        ok, msg = self.local_db.check_integrity()
        self.assertTrue(ok, msg)
        self.assertEqual(self.local_db.get_journal_mode().lower(), "wal")

        if os.name == "posix":
            dir_mode = stat.S_IMODE(os.stat(self.db_path.parent).st_mode)
            file_mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)


if __name__ == "__main__":
    unittest.main()
