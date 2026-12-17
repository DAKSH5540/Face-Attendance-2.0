import secrets
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.attendance_reconciliation_service import (
    AttendanceReconciliationService,
    ReconciliationInvalidResponseError,
    ReconciliationNetworkError,
)
from services.attendance_sync_service import AttendanceSyncService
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


class TestStage1DesktopReconciliation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "reconcile_desktop.db"
        self.enc_key = secrets.token_bytes(32)
        self.db = LocalDatabase(self.db_path, self.enc_key)
        self.db.initialize()
        self.db.save_device_config(
            institute_slug="inst-rec",
            institute_id=10,
            device_id=20,
            device_identifier="dev-20",
            device_name="Gate 20",
            timezone_name="UTC",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def _me_active(
        self,
        generation: str,
        *,
        recovery_point_utc: datetime,
        replay_window_until_utc: datetime,
    ) -> dict:
        return {
            "device_id": 20,
            "institute_id": 10,
            "status": "ACTIVE",
            "recovery_status": "active",
            "recovery_generation": generation,
            "recovery_point_utc": recovery_point_utc.isoformat(),
            "replay_window_until_utc": replay_window_until_utc.isoformat(),
        }

    def test_inactive_recovery_does_not_start_reconciliation(self):
        svc = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(lambda *a, **kw: self.fail("Should not call HTTP")),
        )
        res = svc.reconcile_from_device_me({"recovery_status": "inactive"})
        self.assertEqual(res["status"], "inactive")
        st = svc.get_reconciliation_status()
        self.assertFalse(st["active"])
        self.assertIsNone(st["recovery_generation"])

    def test_candidate_selection_boundary_and_fixed_upper_bound(self):
        now = datetime.now(timezone.utc)
        rp = now - timedelta(hours=2)
        rw = now + timedelta(hours=12)

        # Pre-recovery SYNCED (strictly earlier than rp - 60s) -> skipped
        e_old = self.db.enqueue_attendance(student_id=1, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(
            e_old, "CREATED", synced_at_utc=(rp - timedelta(seconds=120)).isoformat()
        )

        # Within skew buffer (rp - 30s >= rp - 60s) -> included
        e_skew = self.db.enqueue_attendance(student_id=2, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(
            e_skew, "CREATED", synced_at_utc=(rp - timedelta(seconds=30)).isoformat()
        )

        # Legacy SYNCED (synced_at_utc IS NULL) -> included
        e_legacy = self.db.enqueue_attendance(student_id=3, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(e_legacy, "CREATED", synced_at_utc=None)

        # Invalid/unparseable synced_at_utc -> included
        e_bad_ack = self.db.enqueue_attendance(student_id=4, device_event_time_utc=now.isoformat())
        with self.db._transaction() as conn:
            conn.execute(
                "UPDATE attendance_queue SET sync_status='SYNCED', synced_at_utc='bad-ts' WHERE client_event_id=?",
                (e_bad_ack,),
            )

        # PENDING and TERMINAL_REJECTED -> excluded
        e_pending = self.db.enqueue_attendance(student_id=5, device_event_time_utc=now.isoformat())
        e_rejected = self.db.enqueue_attendance(student_id=6, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_terminal_rejected(e_rejected, "INVALID_STUDENT")

        submitted_batches = []

        def _handler(method, url, *, json=None, headers=None):
            submitted_batches.append([e["client_event_id"] for e in json["events"]])
            # Enqueue a new event during reconciliation; it must NOT enter upper_bound_seq
            if len(submitted_batches) == 1:
                self.db.enqueue_attendance(student_id=99, device_event_time_utc=now.isoformat())
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "recovery_generation": "gen-1",
                    "total_received": len(json["events"]),
                    "server_ack_at_utc": now.isoformat(),
                    "results": [
                        {
                            "client_event_id": e["client_event_id"],
                            "student_id": e["student_id"],
                            "outcome": "CREATED" if e["student_id"] == 3 else "DUPLICATE_EVENT",
                        }
                        for e in json["events"]
                    ],
                },
            )

        svc = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_handler),
        )
        res = svc.reconcile_from_device_me(
            self._me_active("gen-1", recovery_point_utc=rp, replay_window_until_utc=rw),
            batch_size=2,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(submitted_batches, [[e_skew, e_legacy], [e_bad_ack]])
        self.assertEqual(res["state"]["upper_bound_seq"], 6)
        self.assertEqual(res["state"]["events_checked"], 3)
        self.assertEqual(res["state"]["events_restored"], 1)
        self.assertEqual(res["state"]["events_already_present"], 2)
        self.assertEqual(res["state"]["completed"], 1)

        # PENDING and newly added event remain untouched
        conn = self.db._connect()
        try:
            p_row = conn.execute(
                "SELECT sync_status FROM attendance_queue WHERE client_event_id = ?",
                (e_pending,),
            ).fetchone()
            self.assertEqual(p_row["sync_status"], "PENDING")
        finally:
            conn.close()

    def test_outcomes_admin_review_and_preserves_synced_status(self):
        now = datetime.now(timezone.utc)
        rp = now - timedelta(hours=1)
        rw = now + timedelta(hours=12)

        e_already = self.db.enqueue_attendance(student_id=1, device_event_time_utc=now.isoformat())
        e_invalid = self.db.enqueue_attendance(student_id=2, device_event_time_utc=now.isoformat())
        e_mismatch = self.db.enqueue_attendance(student_id=3, device_event_time_utc=now.isoformat())
        for cid in (e_already, e_invalid, e_mismatch):
            self.db.mark_attendance_synced(cid, "CREATED", synced_at_utc=now.isoformat())

        def _handler(method, url, *, json=None, headers=None):
            outcomes = {
                e_already: ("ALREADY_MARKED_TODAY", "Already marked"),
                e_invalid: ("INVALID_STUDENT", "Inactive"),
                e_mismatch: ("EVENT_ID_PAYLOAD_MISMATCH", "Payload mismatch"),
            }
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "recovery_generation": "gen-outcomes",
                    "total_received": 3,
                    "server_ack_at_utc": now.isoformat(),
                    "results": [
                        {
                            "client_event_id": e["client_event_id"],
                            "student_id": e["student_id"],
                            "outcome": outcomes[e["client_event_id"]][0],
                            "message": outcomes[e["client_event_id"]][1],
                        }
                        for e in json["events"]
                    ],
                },
            )

        svc = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_handler),
        )
        res = svc.reconcile_from_device_me(
            self._me_active("gen-outcomes", recovery_point_utc=rp, replay_window_until_utc=rw)
        )
        self.assertEqual(res["state"]["events_admin_review"], 3)

        conn = self.db._connect()
        try:
            for cid in (e_already, e_invalid, e_mismatch):
                row = conn.execute(
                    "SELECT sync_status, admin_review_required, reconcile_outcome FROM attendance_queue WHERE client_event_id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(row["sync_status"], "SYNCED")
                self.assertEqual(row["admin_review_required"], 1)
                self.assertIsNotNone(row["reconcile_outcome"])
        finally:
            conn.close()

    def test_partial_malformed_response_and_network_retry_preserve_checkpoint(self):
        now = datetime.now(timezone.utc)
        rp = now - timedelta(hours=1)
        rw = now + timedelta(hours=12)

        e1 = self.db.enqueue_attendance(student_id=1, device_event_time_utc=now.isoformat())
        e2 = self.db.enqueue_attendance(student_id=2, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(e1, "CREATED", synced_at_utc=now.isoformat())
        self.db.mark_attendance_synced(e2, "CREATED", synced_at_utc=now.isoformat())

        # Partial response (missing e2) -> rejected, last_checked_seq stays 0
        svc_bad = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(
                lambda *a, **kw: _FakeResponse(
                    200,
                    {
                        "device_id": 20,
                        "institute_id": 10,
                        "recovery_generation": "gen-retry",
                        "total_received": 2,
                        "server_ack_at_utc": now.isoformat(),
                        "results": [
                            {"client_event_id": e1, "student_id": 1, "outcome": "CREATED"}
                        ],
                    },
                )
            ),
        )
        with self.assertRaises(ReconciliationInvalidResponseError):
            svc_bad.reconcile_from_device_me(
                self._me_active("gen-retry", recovery_point_utc=rp, replay_window_until_utc=rw)
            )
        self.assertEqual(self.db.get_reconciliation_state()["last_checked_seq"], 0)

        # Network error -> rejected, last_checked_seq stays 0
        def _net_err(*a, **kw):
            raise requests.ConnectionError("lost response")

        svc_net = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_net_err),
        )
        with self.assertRaises(ReconciliationNetworkError):
            svc_net.reconcile_from_device_me(
                self._me_active("gen-retry", recovery_point_utc=rp, replay_window_until_utc=rw)
            )
        self.assertEqual(self.db.get_reconciliation_state()["last_checked_seq"], 0)

        # Retry with valid response succeeds with same client_event_ids
        seen_ids = []

        def _ok_handler(method, url, *, json=None, headers=None):
            seen_ids.extend(e["client_event_id"] for e in json["events"])
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "recovery_generation": "gen-retry",
                    "total_received": 2,
                    "server_ack_at_utc": now.isoformat(),
                    "results": [
                        {"client_event_id": e["client_event_id"], "student_id": e["student_id"], "outcome": "DUPLICATE_EVENT"}
                        for e in json["events"]
                    ],
                },
            )

        svc_ok = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_ok_handler),
        )
        res = svc_ok.reconcile_from_device_me(
            self._me_active("gen-retry", recovery_point_utc=rp, replay_window_until_utc=rw)
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(seen_ids, [e1, e2])

    def test_restart_resume_supersession_and_expired_window(self):
        now = datetime.now(timezone.utc)
        rp = now - timedelta(hours=1)
        rw = now + timedelta(hours=12)

        e1 = self.db.enqueue_attendance(student_id=1, device_event_time_utc=now.isoformat())
        e2 = self.db.enqueue_attendance(student_id=2, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(e1, "CREATED", synced_at_utc=now.isoformat())
        self.db.mark_attendance_synced(e2, "CREATED", synced_at_utc=now.isoformat())

        calls = {"n": 0}

        def _fail_second_batch(method, url, *, json=None, headers=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise requests.ConnectionError("crash mid-run")
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "recovery_generation": "gen-crash",
                    "total_received": 1,
                    "server_ack_at_utc": now.isoformat(),
                    "results": [
                        {
                            "client_event_id": json["events"][0]["client_event_id"],
                            "student_id": json["events"][0]["student_id"],
                            "outcome": "CREATED",
                        }
                    ],
                },
            )

        svc1 = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_fail_second_batch),
        )
        with self.assertRaises(ReconciliationNetworkError):
            svc1.reconcile_from_device_me(
                self._me_active("gen-crash", recovery_point_utc=rp, replay_window_until_utc=rw),
                batch_size=1,
            )

        # Simulate restart: new LocalDatabase & service; new event enqueued must NOT change upper_bound_seq
        reopened_db = LocalDatabase(self.db_path, self.enc_key)
        reopened_db.initialize()
        e_new = reopened_db.enqueue_attendance(student_id=99, device_event_time_utc=now.isoformat())
        reopened_db.mark_attendance_synced(e_new, "CREATED", synced_at_utc=now.isoformat())

        resumed_ids = []

        def _resume_handler(method, url, *, json=None, headers=None):
            resumed_ids.extend(e["client_event_id"] for e in json["events"])
            return _FakeResponse(
                200,
                {
                    "device_id": 20,
                    "institute_id": 10,
                    "recovery_generation": "gen-crash",
                    "total_received": len(json["events"]),
                    "server_ack_at_utc": now.isoformat(),
                    "results": [
                        {
                            "client_event_id": e["client_event_id"],
                            "student_id": e["student_id"],
                            "outcome": "CREATED",
                        }
                        for e in json["events"]
                    ],
                },
            )

        svc2 = AttendanceReconciliationService(
            local_db=reopened_db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(_resume_handler),
        )
        res2 = svc2.reconcile_from_device_me(
            self._me_active("gen-crash", recovery_point_utc=rp, replay_window_until_utc=rw),
            batch_size=1,
        )
        self.assertEqual(res2["status"], "completed")
        self.assertEqual(resumed_ids, [e2])
        self.assertEqual(res2["state"]["upper_bound_seq"], 2)

        # Expired window pauses without deleting queue
        svc_exp = AttendanceReconciliationService(
            local_db=reopened_db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(lambda *a, **kw: self.fail("Should not call HTTP when expired")),
        )
        res_exp = svc_exp.reconcile_from_device_me(
            self._me_active(
                "gen-expired",
                recovery_point_utc=rp,
                replay_window_until_utc=now - timedelta(minutes=1),
            )
        )
        self.assertEqual(res_exp["status"], "expired")
        self.assertEqual(res_exp["state"]["completed"], 0)
        self.assertEqual(res_exp["state"]["upper_bound_seq"], 3)

        # New generation supersedes cleanly
        superseded_ids = []
        svc3 = AttendanceReconciliationService(
            local_db=reopened_db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(
                lambda m, u, json=None, headers=None: (
                    superseded_ids.extend(e["client_event_id"] for e in json["events"]),
                    _FakeResponse(
                        200,
                        {
                            "device_id": 20,
                            "institute_id": 10,
                            "recovery_generation": "gen-2",
                            "total_received": len(json["events"]),
                            "server_ack_at_utc": now.isoformat(),
                            "results": [
                                {"client_event_id": e["client_event_id"], "student_id": e["student_id"], "outcome": "DUPLICATE_EVENT"}
                                for e in json["events"]
                            ],
                        },
                    ),
                )[1]
            ),
        )
        res3 = svc3.reconcile_from_device_me(
            self._me_active("gen-2", recovery_point_utc=rp, replay_window_until_utc=rw)
        )
        self.assertEqual(res3["status"], "completed")
        self.assertEqual(superseded_ids, [e1, e2, e_new])

    def test_concurrent_normal_sync_and_reconciliation_via_sync_gate(self):
        now = datetime.now(timezone.utc)
        rp = now - timedelta(hours=1)
        rw = now + timedelta(hours=12)

        e_synced = self.db.enqueue_attendance(student_id=1, device_event_time_utc=now.isoformat())
        self.db.mark_attendance_synced(e_synced, "CREATED", synced_at_utc=now.isoformat())
        e_pending = self.db.enqueue_attendance(student_id=2, device_event_time_utc=now.isoformat())

        rec_svc = AttendanceReconciliationService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(
                lambda m, u, json=None, headers=None: _FakeResponse(
                    200,
                    {
                        "device_id": 20,
                        "institute_id": 10,
                        "recovery_generation": "gen-conc",
                        "total_received": len(json["events"]),
                        "server_ack_at_utc": now.isoformat(),
                        "results": [
                            {"client_event_id": e["client_event_id"], "student_id": e["student_id"], "outcome": "DUPLICATE_EVENT"}
                            for e in json["events"]
                        ],
                    },
                )
            ),
        )
        att_svc = AttendanceSyncService(
            local_db=self.db,
            auth_service=_FakeAuthService(),
            transport=_FakeTransport(
                lambda m, u, json=None, headers=None: _FakeResponse(
                    200,
                    {
                        "device_id": 20,
                        "institute_id": 10,
                        "total_received": len(json["events"]),
                        "server_ack_at_utc": now.isoformat(),
                        "results": [
                            {"client_event_id": e["client_event_id"], "student_id": e["student_id"], "outcome": "CREATED"}
                            for e in json["events"]
                        ],
                    },
                )
            ),
        )

        errors = []

        def _run_rec():
            try:
                rec_svc.reconcile_from_device_me(
                    self._me_active("gen-conc", recovery_point_utc=rp, replay_window_until_utc=rw)
                )
            except Exception as exc:
                errors.append(exc)

        def _run_att():
            try:
                att_svc.sync_pending_attendance()
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_run_rec)
        t2 = threading.Thread(target=_run_att)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(errors, [])

        conn = self.db._connect()
        try:
            p_row = conn.execute(
                "SELECT sync_status FROM attendance_queue WHERE client_event_id = ?",
                (e_pending,),
            ).fetchone()
            self.assertEqual(p_row["sync_status"], "SYNCED")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
