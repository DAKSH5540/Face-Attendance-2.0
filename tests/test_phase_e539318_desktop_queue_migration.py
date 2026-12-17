import os
import secrets
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.attendance_sync_service import AttendanceNetworkError, AttendanceSyncService
from services.local_db import LocalDatabase


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeTransport:
    def __init__(self, handler):
        self._handler = handler

    def request(self, method, url, *, params=None, json=None, headers=None, timeout=15.0):
        return self._handler(method, url, json=json, headers=headers)


class _FakeAuthService:
    def get_valid_token(self) -> str:
        return "fake-device-jwt"

    def clear_token(self) -> None:
        pass


def _create_legacy_db(db_path: Path, rows: list[tuple]) -> None:
    """Create a pre-migration attendance_queue table with client_event_id as PK."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE attendance_queue (
                client_event_id TEXT PRIMARY KEY,
                student_id INTEGER NOT NULL,
                device_event_time_utc TEXT NOT NULL,
                confidence_score REAL,
                sync_status TEXT NOT NULL CHECK (sync_status IN ('PENDING', 'SYNCED', 'TERMINAL_REJECTED')),
                server_outcome TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        for row in rows:
            conn.execute(
                """
                INSERT INTO attendance_queue (
                    client_event_id, student_id, device_event_time_utc, confidence_score,
                    sync_status, server_outcome, retry_count, next_retry_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        conn.commit()
    finally:
        conn.close()


class TestPhaseE539318DesktopQueueMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "local_kiosk.db"
        self.enc_key = secrets.token_bytes(32)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _seed_device_config(self, db: LocalDatabase) -> None:
        db.save_device_config(
            institute_slug="inst-test",
            institute_id=10,
            device_id=20,
            device_identifier="dev-20",
            device_name="Gate 20",
            timezone_name="UTC",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )

    def test_migrate_empty_legacy_database_and_idempotent_reinit(self):
        _create_legacy_db(self.db_path, [])
        db = LocalDatabase(self.db_path, self.enc_key)
        db.initialize()
        # Repeated initialization must be idempotent
        db.initialize()

        conn = db._connect()
        try:
            cols = {
                r["name"]: r
                for r in conn.execute("PRAGMA table_info(attendance_queue)").fetchall()
            }
            self.assertIn("local_seq", cols)
            self.assertEqual(cols["local_seq"]["pk"], 1)
            self.assertIn("synced_at_utc", cols)
            self.assertIn("sync_outcome", cols)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attendance_queue").fetchone()[0], 0)
        finally:
            conn.close()

    def test_migrate_populated_legacy_database_preserves_all_statuses_and_fields(self):
        legacy_rows = [
            (
                "evt-synced-1",
                101,
                "2026-12-10T08:00:00+00:00",
                0.95,
                "SYNCED",
                "CREATED",
                0,
                None,
                "2026-12-10T08:00:01+00:00",
            ),
            (
                "evt-pending-2",
                102,
                "2026-12-10T08:05:00+00:00",
                0.88,
                "PENDING",
                "NETWORK_ERROR",
                2,
                "2026-12-10T08:10:00+00:00",
                "2026-12-10T08:05:01+00:00",
            ),
            (
                "evt-rejected-3",
                103,
                "2026-12-10T08:06:00+00:00",
                None,
                "TERMINAL_REJECTED",
                "INVALID_STUDENT: Student not found",
                1,
                None,
                "2026-12-10T08:06:01+00:00",
            ),
        ]
        _create_legacy_db(self.db_path, legacy_rows)

        db = LocalDatabase(self.db_path, self.enc_key)
        db.initialize()
        db.initialize()

        conn = db._connect()
        try:
            migrated = conn.execute(
                "SELECT * FROM attendance_queue ORDER BY local_seq ASC"
            ).fetchall()
            self.assertEqual(len(migrated), 3)

            seqs = [r["local_seq"] for r in migrated]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 3)

            by_id = {r["client_event_id"]: dict(r) for r in migrated}
            self.assertEqual(set(by_id.keys()), {"evt-synced-1", "evt-pending-2", "evt-rejected-3"})

            # SYNCED row preserved; legacy synced_at_utc remains NULL (not fabricated)
            s = by_id["evt-synced-1"]
            self.assertEqual(s["student_id"], 101)
            self.assertEqual(s["device_event_time_utc"], "2026-12-10T08:00:00+00:00")
            self.assertAlmostEqual(s["confidence_score"], 0.95)
            self.assertEqual(s["sync_status"], "SYNCED")
            self.assertEqual(s["server_outcome"], "CREATED")
            self.assertEqual(s["sync_outcome"], "CREATED")
            self.assertIsNone(s["synced_at_utc"])
            self.assertEqual(s["created_at"], "2026-12-10T08:00:01+00:00")

            # PENDING row preserved
            p = by_id["evt-pending-2"]
            self.assertEqual(p["sync_status"], "PENDING")
            self.assertEqual(p["retry_count"], 2)
            self.assertEqual(p["next_retry_at"], "2026-12-10T08:10:00+00:00")
            self.assertIsNone(p["synced_at_utc"])
            self.assertIsNone(p["sync_outcome"])

            # TERMINAL_REJECTED row preserved
            t = by_id["evt-rejected-3"]
            self.assertEqual(t["sync_status"], "TERMINAL_REJECTED")
            self.assertEqual(t["server_outcome"], "INVALID_STUDENT: Student not found")
            self.assertIsNone(t["synced_at_utc"])

            # client_event_id uniqueness enforced
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO attendance_queue (
                        client_event_id, student_id, device_event_time_utc, confidence_score,
                        sync_status, server_outcome, retry_count, next_retry_at, created_at
                    ) VALUES ('evt-synced-1', 999, '2026-12-10T09:00:00+00:00', NULL, 'PENDING', NULL, 0, NULL, '2026-12-10T09:00:00+00:00')
                    """
                )
        finally:
            conn.close()

    def test_interrupted_migration_rolls_back_without_losing_rows(self):
        legacy_rows = [
            (
                "evt-keep-1",
                55,
                "2026-12-10T08:00:00+00:00",
                0.9,
                "PENDING",
                None,
                0,
                None,
                "2026-12-10T08:00:01+00:00",
            )
        ]
        _create_legacy_db(self.db_path, legacy_rows)
        db = LocalDatabase(self.db_path, self.enc_key)

        original_migrate = db._migrate_attendance_queue

        def _failing_migrate(conn):
            original_migrate(conn)
            raise RuntimeError("Simulated crash mid-migration")

        with patch.object(db, "_migrate_attendance_queue", side_effect=_failing_migrate):
            with self.assertRaises(RuntimeError):
                db.initialize()

        # Verify original table and row are completely intact
        conn = db._connect()
        try:
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(attendance_queue)").fetchall()
            }
            self.assertNotIn("local_seq", cols)
            rows = conn.execute("SELECT client_event_id, student_id FROM attendance_queue").fetchall()
            self.assertEqual([(r["client_event_id"], r["student_id"]) for r in rows], [("evt-keep-1", 55)])
        finally:
            conn.close()

        # Subsequent clean initialize succeeds
        db.initialize()
        conn = db._connect()
        try:
            rows = conn.execute("SELECT local_seq, client_event_id FROM attendance_queue").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["client_event_id"], "evt-keep-1")
            self.assertEqual(rows[0]["local_seq"], 1)
        finally:
            conn.close()

    def test_acknowledgement_persistence_outcomes_legacy_invalid_and_repeated_sync(self):
        db = LocalDatabase(self.db_path, self.enc_key)
        db.initialize()
        self._seed_device_config(db)

        now_iso = datetime.now(timezone.utc).isoformat()
        ack_ts_1 = "2026-12-12T10:00:00.123456Z"
        ack_ts_2 = "2026-12-12T10:05:00+00:00"

        e_created = db.enqueue_attendance(student_id=1, device_event_time_utc=now_iso)
        e_already = db.enqueue_attendance(student_id=2, device_event_time_utc=now_iso)
        e_dup = db.enqueue_attendance(student_id=3, device_event_time_utc=now_iso)
        e_invalid_stu = db.enqueue_attendance(student_id=4, device_event_time_utc=now_iso)
        e_partial_missing = db.enqueue_attendance(student_id=5, device_event_time_utc=now_iso)

        def _handler(method, url, *, json=None, headers=None):
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "total_received": 5,
                    "server_ack_at_utc": ack_ts_1,
                    "results": [
                        {"client_event_id": e_created, "student_id": 1, "outcome": "CREATED"},
                        {"client_event_id": e_already, "student_id": 2, "outcome": "ALREADY_MARKED_TODAY"},
                        {"client_event_id": e_dup, "student_id": 3, "outcome": "DUPLICATE_EVENT"},
                        {
                            "client_event_id": e_invalid_stu,
                            "student_id": 4,
                            "outcome": "INVALID_STUDENT",
                            "message": "Inactive",
                        },
                        # e_partial_missing intentionally omitted
                    ],
                },
            )

        sync_svc = AttendanceSyncService(
            local_db=db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_handler),
        )
        summary = sync_svc.sync_pending_attendance()
        self.assertEqual(summary["synced"], 3)
        self.assertEqual(summary["terminal_rejected"], 1)
        self.assertEqual(summary["retry_scheduled"], 1)

        conn = db._connect()
        try:
            rows = {
                r["client_event_id"]: dict(r)
                for r in conn.execute("SELECT * FROM attendance_queue").fetchall()
            }
            for cid, expected_outcome in (
                (e_created, "CREATED"),
                (e_already, "ALREADY_MARKED_TODAY"),
                (e_dup, "DUPLICATE_EVENT"),
            ):
                self.assertEqual(rows[cid]["sync_status"], "SYNCED")
                self.assertEqual(rows[cid]["sync_outcome"], expected_outcome)
                self.assertEqual(rows[cid]["synced_at_utc"], "2026-12-12T10:00:00.123456+00:00")

            self.assertEqual(rows[e_invalid_stu]["sync_status"], "TERMINAL_REJECTED")
            self.assertEqual(rows[e_invalid_stu]["sync_outcome"], "INVALID_STUDENT")
            self.assertIsNone(rows[e_invalid_stu]["synced_at_utc"])

            self.assertEqual(rows[e_partial_missing]["sync_status"], "PENDING")
            self.assertIsNone(rows[e_partial_missing]["synced_at_utc"])
        finally:
            conn.close()

        # Repeated sync must NOT overwrite existing valid synced_at_utc
        db.mark_attendance_synced(
            e_created,
            "DUPLICATE_EVENT",
            synced_at_utc=ack_ts_2,
            sync_outcome="DUPLICATE_EVENT",
        )
        conn = db._connect()
        try:
            row = conn.execute(
                "SELECT synced_at_utc FROM attendance_queue WHERE client_event_id = ?",
                (e_created,),
            ).fetchone()
            self.assertEqual(row["synced_at_utc"], "2026-12-12T10:00:00.123456+00:00")
        finally:
            conn.close()

        # Legacy backend response without server_ack_at_utc & invalid timestamp response
        e_legacy = db.enqueue_attendance(student_id=6, device_event_time_utc=now_iso)
        e_bad_ts = db.enqueue_attendance(student_id=7, device_event_time_utc=now_iso)

        # Wait past retry backoff by clearing next_retry_at for e_partial_missing or test separately
        with db._transaction() as conn:
            conn.execute("DELETE FROM attendance_queue WHERE client_event_id = ?", (e_partial_missing,))

        def _legacy_handler(method, url, *, json=None, headers=None):
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "total_received": 1,
                    # No server_ack_at_utc
                    "results": [
                        {"client_event_id": e_legacy, "student_id": 6, "outcome": "CREATED"},
                    ],
                },
            )

        with db._transaction() as conn:
            conn.execute("UPDATE attendance_queue SET next_retry_at = '2099-01-01T00:00:00+00:00' WHERE client_event_id = ?", (e_bad_ts,))

        AttendanceSyncService(
            local_db=db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_legacy_handler),
        ).sync_pending_attendance()

        with db._transaction() as conn:
            conn.execute("UPDATE attendance_queue SET next_retry_at = NULL WHERE client_event_id = ?", (e_bad_ts,))

        def _bad_ts_handler(method, url, *, json=None, headers=None):
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "total_received": 1,
                    "server_ack_at_utc": "not-a-timestamp",
                    "results": [
                        {"client_event_id": e_bad_ts, "student_id": 7, "outcome": "CREATED"},
                    ],
                },
            )

        AttendanceSyncService(
            local_db=db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_bad_ts_handler),
        ).sync_pending_attendance()

        conn = db._connect()
        try:
            r_leg = conn.execute(
                "SELECT sync_status, sync_outcome, synced_at_utc FROM attendance_queue WHERE client_event_id = ?",
                (e_legacy,),
            ).fetchone()
            self.assertEqual(r_leg["sync_status"], "SYNCED")
            self.assertEqual(r_leg["sync_outcome"], "CREATED")
            self.assertIsNone(r_leg["synced_at_utc"])

            r_bad = conn.execute(
                "SELECT sync_status, sync_outcome, synced_at_utc FROM attendance_queue WHERE client_event_id = ?",
                (e_bad_ts,),
            ).fetchone()
            self.assertEqual(r_bad["sync_status"], "SYNCED")
            self.assertEqual(r_bad["sync_outcome"], "CREATED")
            self.assertIsNone(r_bad["synced_at_utc"])
        finally:
            conn.close()

    def test_transient_network_failure_keeps_pending_without_ack(self):
        import requests as req_lib

        db = LocalDatabase(self.db_path, self.enc_key)
        db.initialize()
        self._seed_device_config(db)

        cid = db.enqueue_attendance(
            student_id=10,
            device_event_time_utc=datetime.now(timezone.utc).isoformat(),
        )

        def _net_fail(method, url, *, json=None, headers=None):
            raise req_lib.ConnectionError("offline")

        svc = AttendanceSyncService(
            local_db=db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_net_fail),
        )
        with self.assertRaises(AttendanceNetworkError):
            svc.sync_pending_attendance()

        conn = db._connect()
        try:
            row = conn.execute(
                "SELECT sync_status, synced_at_utc, sync_outcome, retry_count FROM attendance_queue WHERE client_event_id = ?",
                (cid,),
            ).fetchone()
            self.assertEqual(row["sync_status"], "PENDING")
            self.assertIsNone(row["synced_at_utc"])
            self.assertIsNone(row["sync_outcome"])
            self.assertEqual(row["retry_count"], 1)
        finally:
            conn.close()

    def test_reconciliation_checkpoint_persistence_singleton_and_generation_change(self):
        db = LocalDatabase(self.db_path, self.enc_key)
        db.initialize()

        cid = db.enqueue_attendance(
            student_id=99,
            device_event_time_utc=datetime.now(timezone.utc).isoformat(),
        )

        state0 = db.get_reconciliation_state()
        self.assertIsNotNone(state0)
        self.assertEqual(state0["id"], 1)
        self.assertEqual(state0["last_checked_seq"], 0)
        self.assertEqual(state0["completed"], 0)
        self.assertIsNone(state0["active_recovery_generation"])

        # Singleton constraint rejects id != 1
        with db._transaction() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO reconciliation_state (id, last_checked_seq, completed) VALUES (2, 0, 0)"
                )

        updated = db.update_reconciliation_state(
            active_recovery_generation="gen-uuid-1",
            recovery_point_utc="2026-12-12T09:00:00+00:00",
            replay_window_until_utc="2026-12-19T09:00:00+00:00",
            last_checked_seq=5,
            upper_bound_seq=10,
            completed=False,
        )
        self.assertEqual(updated["active_recovery_generation"], "gen-uuid-1")
        self.assertEqual(updated["last_checked_seq"], 5)
        self.assertEqual(updated["upper_bound_seq"], 10)
        self.assertEqual(updated["completed"], 0)

        # Reopen LocalDatabase and verify checkpoint + queue history persist
        reopened = LocalDatabase(self.db_path, self.enc_key)
        reopened.initialize()
        loaded = reopened.get_reconciliation_state()
        self.assertEqual(loaded["active_recovery_generation"], "gen-uuid-1")
        self.assertEqual(loaded["last_checked_seq"], 5)

        # Represent generation change without deleting queue history
        gen2 = reopened.update_reconciliation_state(
            active_recovery_generation="gen-uuid-2",
            recovery_point_utc="2026-12-12T11:00:00+00:00",
            replay_window_until_utc="2026-12-19T11:00:00+00:00",
            last_checked_seq=0,
            upper_bound_seq=1,
            completed=False,
        )
        self.assertEqual(gen2["active_recovery_generation"], "gen-uuid-2")
        self.assertEqual(gen2["last_checked_seq"], 0)

        conn = reopened._connect()
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM attendance_queue WHERE client_event_id = ?", (cid,)).fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
