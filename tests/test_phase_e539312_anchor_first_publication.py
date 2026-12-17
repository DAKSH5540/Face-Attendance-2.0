import hashlib
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.recovery import (
    FileRecoveryManifestStore,
    LocalFileRecoverySequenceAnchor,
    RecoveryAnchorUnavailableError,
    RecoveryKeyRing,
    RecoveryManifestError,
    RecoveryRollbackError,
    RecoveryStatus,
    parse_verify_keys,
)


class PhaseE539312AnchorFirstPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.manifest_path = self.root / "recovery_manifest.json"
        self.anchor_path = self.root / "recovery_anchor.json"
        self.key_v1 = "test-only-production-hmac-key-v1-32bytes!!"
        self.key_v2 = "test-only-production-hmac-key-v2-32bytes!!"
        self.rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        self.rw = datetime.now(timezone.utc) + timedelta(days=7)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_store(self, *, anchor=None, key_id="v1", hmac_key=None, verify_keys=None):
        return FileRecoveryManifestStore(
            self.manifest_path,
            key_id=key_id,
            hmac_key=hmac_key or self.key_v1,
            verify_keys=verify_keys,
            anchor=anchor or LocalFileRecoverySequenceAnchor(self.anchor_path),
            environment="production",
        )

    def test_01_anchor_reservation_and_manifest_publication_succeeds(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        m = store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Normal anchor-first publish",
        )
        a_state = anchor.read_anchor()
        self.assertIsNotNone(a_state)
        self.assertEqual(a_state.highest_sequence, m.sequence_number)
        self.assertEqual(a_state.recovery_generation, m.recovery_generation)
        self.assertEqual(a_state.status, "committed")
        self.assertEqual(
            a_state.manifest_digest,
            hashlib.sha256(self.manifest_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(store.evaluate().status, RecoveryStatus.ACTIVE)

    def test_02_anchor_reservation_failure_leaves_existing_manifest_unchanged(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Initial manifest",
        )
        original_bytes = self.manifest_path.read_bytes()

        with patch.object(
            anchor,
            "reserve_anchor",
            side_effect=RecoveryAnchorUnavailableError("Anchor down"),
        ):
            with self.assertRaises(RecoveryAnchorUnavailableError):
                store.publish(
                    recovery_point_utc=self.rp,
                    replay_window_until_utc=self.rw,
                    reason="Should not touch manifest",
                )

        self.assertEqual(self.manifest_path.read_bytes(), original_bytes)
        self.assertEqual(store.evaluate().status, RecoveryStatus.ACTIVE)

    def test_03_04_05_manifest_write_failure_pending_state_and_idempotent_retry(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 1",
        )

        # Prepare exact signed manifest for Gen 2
        signed_gen2 = store.build_signed_bytes(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 2",
        )

        # Simulate Scenario B: anchor reservation succeeds, manifest write fails
        with patch.object(
            store, "_write_manifest_bytes_atomically", side_effect=OSError("disk error")
        ):
            with self.assertRaises(OSError):
                store.publish_signed_bytes(signed_gen2)

        # Anchor is ahead (reserved); evaluation reports INVALID + pending_publication=True
        # and NEVER reports old Gen 1 manifest as ACTIVE
        state = store.evaluate()
        self.assertEqual(state.status, RecoveryStatus.INVALID)
        self.assertTrue(state.pending_publication)
        self.assertIsNone(state.manifest)

        # Retrying with a DIFFERENT digest at same seq+gen is rejected
        different_bytes = store.build_signed_bytes(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Different content",
            sequence_number=2,
            recovery_generation=anchor.read_anchor().recovery_generation,
        )
        with self.assertRaises(RecoveryRollbackError):
            store.publish_signed_bytes(different_bytes)

        # Retrying the EXACT same signed manifest completes publication idempotently
        published = store.publish_signed_bytes(signed_gen2)
        self.assertEqual(published.sequence_number, 2)
        self.assertEqual(anchor.read_anchor().status, "committed")
        self.assertEqual(store.evaluate().status, RecoveryStatus.ACTIVE)

    def test_06_manifest_digest_mismatch_is_invalid(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        m = store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 1",
        )
        # Re-sign a different payload at the SAME sequence & generation (same key, different digest)
        alt_bytes = store.build_signed_bytes(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Altered reason with valid signature",
            sequence_number=m.sequence_number,
            recovery_generation=m.recovery_generation,
        )
        self.manifest_path.write_bytes(alt_bytes)
        self.assertEqual(store.evaluate().status, RecoveryStatus.INVALID)

    def test_07_08_lower_sequence_and_reused_generation_rejected(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        m1 = store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 1",
            sequence_number=5,
        )
        with self.assertRaises(RecoveryRollbackError):
            store.publish(
                recovery_point_utc=self.rp,
                replay_window_until_utc=self.rw,
                reason="Lower seq",
                sequence_number=4,
            )
        with self.assertRaises(RecoveryRollbackError):
            store.publish(
                recovery_point_utc=self.rp,
                replay_window_until_utc=self.rw,
                reason="Reused gen",
                sequence_number=6,
                recovery_generation=m1.recovery_generation,
            )

    def test_09_concurrent_publishers_cas_conflict_no_overwrite(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        b1 = store.build_signed_bytes(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Publisher A",
            sequence_number=1,
        )
        b2 = store.build_signed_bytes(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Publisher B",
            sequence_number=1,
        )
        barrier = threading.Barrier(2)

        def _run(raw: bytes):
            barrier.wait(timeout=5)
            return store.publish_signed_bytes(raw)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run, b1)
            f2 = pool.submit(_run, b2)
            outcomes = []
            for f in (f1, f2):
                try:
                    outcomes.append(("ok", f.result().recovery_generation))
                except RecoveryRollbackError:
                    outcomes.append(("conflict", None))

        self.assertEqual(sorted(x[0] for x in outcomes), ["conflict", "ok"])

    def test_10_crash_after_manifest_write_before_commit_is_recoverable(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        with patch.object(anchor, "commit_anchor", side_effect=RuntimeError("crash before commit")):
            with self.assertRaises(RuntimeError):
                store.publish(
                    recovery_point_utc=self.rp,
                    replay_window_until_utc=self.rw,
                    reason="Scenario C",
                )
        # Anchor status is still "reserved" -> evaluate() MUST return INVALID until committed
        self.assertEqual(anchor.read_anchor().status, "reserved")
        st_reserved = store.evaluate()
        self.assertEqual(st_reserved.status, RecoveryStatus.INVALID)
        self.assertTrue(st_reserved.pending_publication)
        # Resuming commits the exact staged manifest and transitions to ACTIVE
        store.resume()
        self.assertEqual(anchor.read_anchor().status, "committed")
        self.assertEqual(store.evaluate().status, RecoveryStatus.ACTIVE)

    def test_11_key_rotation_removal_unknown_kid_short_key_and_malformed_verify_keys(self):
        # Short production key rejected (< 32 bytes)
        with self.assertRaises(RecoveryManifestError):
            RecoveryKeyRing(active_key="too-short", environment="production")

        # Malformed verify_keys rejected instead of silently skipped
        for bad in ("v1_without_equals", "v1=ok,badpair", "v1=", "=secret", "{bad-json"):
            with self.assertRaises(RecoveryManifestError):
                parse_verify_keys(bad)

        # Sign with v1, rotate to v2 keeping v1 -> valid; remove v1 -> INVALID; unknown kid -> INVALID
        store_v1 = self._make_store(key_id="v1", hmac_key=self.key_v1)
        store_v1.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="v1 manifest",
        )
        store_v2_with_v1 = self._make_store(
            key_id="v2",
            hmac_key=self.key_v2,
            verify_keys={"v1": self.key_v1.encode("utf-8")},
        )
        self.assertEqual(store_v2_with_v1.evaluate().status, RecoveryStatus.ACTIVE)

        store_v2_only = self._make_store(key_id="v2", hmac_key=self.key_v2, verify_keys={})
        self.assertEqual(store_v2_only.evaluate().status, RecoveryStatus.INVALID)


if __name__ == "__main__":
    unittest.main()
