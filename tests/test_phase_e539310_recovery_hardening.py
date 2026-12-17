import asyncio
import json
import os
import stat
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

from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.main  # noqa: F401
from app.api import device_auth as device_auth_api
from app.api.device_auth import reset_device_auth_rate_limiter
from app.core import config as app_config
from app.core import recovery as recovery_mod
from app.core.auth import create_device_access_token
from app.core.recovery import (
    AnchorState,
    FileRecoveryManifestStore,
    LocalFileRecoverySequenceAnchor,
    RecoveryAnchorUnavailableError,
    RecoveryKeyRing,
    RecoveryManifestError,
    RecoveryStatus,
    UnanchoredSequenceAnchor,
)
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.device import Device
from app.models.institute import Institute


def _http_request(method: str, path: str, *, token: str = None):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        status_code = None
        resp_body = bytearray()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                resp_body.extend(message.get("body", b""))

        await app.main.app(scope, receive, send)
        raw_text = resp_body.decode("utf-8")
        try:
            parsed = json.loads(raw_text) if raw_text else None
        except json.JSONDecodeError:
            parsed = raw_text
        return status_code, parsed

    return asyncio.run(_call())


class PhaseE539310RecoveryHardeningUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.manifest_path = self.root / "recovery_manifest.json"
        self.anchor_path = self.root / "recovery_anchor.json"
        self.rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        self.rw = datetime.now(timezone.utc) + timedelta(days=7)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01_key_management_rotation_unknown_kid_and_secret_key_independence(self):
        # Production rejects missing dedicated HMAC key
        with self.assertRaises(RecoveryManifestError):
            RecoveryKeyRing(active_key=None, environment="production")

        # Sign with v1 key
        store_v1 = FileRecoveryManifestStore(
            self.manifest_path,
            key_id="v1",
            hmac_key="independent-recovery-key-v1-32bytes-test",
            environment="production",
        )
        m1 = store_v1.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Signed with v1",
        )
        self.assertEqual(m1.key_id, "v1")

        # Rotating SECRET_KEY does NOT invalidate manifest signed with independent key
        with patch.object(recovery_mod, "SECRET_KEY", "completely-different-jwt-secret-key"):
            self.assertEqual(store_v1.evaluate().status, RecoveryStatus.ACTIVE)

        # Rotate to v2 while retaining v1 in verify_keys -> v1 manifest still verifies
        store_v2 = FileRecoveryManifestStore(
            self.manifest_path,
            key_id="v2",
            hmac_key="independent-recovery-key-v2-32bytes-test",
            verify_keys={"v1": b"independent-recovery-key-v1-32bytes-test"},
            environment="production",
        )
        state_v1 = store_v2.evaluate()
        self.assertEqual(state_v1.status, RecoveryStatus.ACTIVE)
        self.assertEqual(state_v1.manifest.key_id, "v1")

        # Publish new manifest -> signed with v2
        m2 = store_v2.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Signed with v2",
        )
        self.assertEqual(m2.key_id, "v2")

        # Unknown kid rejected -> INVALID
        store_unknown = FileRecoveryManifestStore(
            self.manifest_path,
            key_id="v3",
            hmac_key="independent-recovery-key-v3-32bytes-test",
            environment="production",
        )
        self.assertEqual(store_unknown.evaluate().status, RecoveryStatus.INVALID)

    def test_02_rollback_anchor_detection_and_unanchored_mode(self):
        # Unanchored mode reports rollback_protection == "unavailable"
        unanchored = FileRecoveryManifestStore(
            self.manifest_path,
            hmac_key="test-only-hmac-key-for-prod-32bytes-01",
            anchor=UnanchoredSequenceAnchor(),
            environment="production",
        )
        unanchored.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Unanchored",
        )
        st_un = unanchored.evaluate()
        self.assertEqual(st_un.status, RecoveryStatus.ACTIVE)
        self.assertEqual(st_un.rollback_protection, "unavailable")

        # Anchored store (local_dev_only)
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        anchored = FileRecoveryManifestStore(
            self.manifest_path,
            hmac_key="test-only-hmac-key-for-prod-32bytes-01",
            anchor=anchor,
            environment="production",
        )
        anchored.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 1",
            sequence_number=10,
        )
        old_bytes = self.manifest_path.read_bytes()

        anchored.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Gen 2",
        )
        st_ok = anchored.evaluate()
        self.assertEqual(st_ok.status, RecoveryStatus.ACTIVE)
        self.assertEqual(st_ok.rollback_protection, "local_dev_only")

        # 1. Restoring older validly signed manifest detected -> INVALID
        self.manifest_path.write_bytes(old_bytes)
        self.assertEqual(anchored.evaluate().status, RecoveryStatus.INVALID)

        # 2. Manifest deleted after active generation -> INVALID
        self.manifest_path.unlink()
        self.assertEqual(anchored.evaluate().status, RecoveryStatus.INVALID)

        # 3. Manifest and anchor generation mismatch at same sequence -> INVALID
        self.manifest_path.write_bytes(old_bytes)
        anchor._write_anchor_unlocked(
            AnchorState(
                highest_sequence=10,
                recovery_generation="00000000-0000-0000-0000-000000000099",
            )
        )
        self.assertEqual(anchored.evaluate().status, RecoveryStatus.INVALID)

        # 4. Anchor unavailable -> UNAVAILABLE
        class _BrokenAnchor:
            mode = "external"

            def read_anchor(self):
                raise RecoveryAnchorUnavailableError("Control plane timeout")

            def record_anchor(self, sequence_number, recovery_generation):
                pass

        broken_anchored = FileRecoveryManifestStore(
            self.manifest_path,
            hmac_key="test-only-hmac-key-for-prod-32bytes-01",
            anchor=_BrokenAnchor(),
            environment="production",
        )
        self.assertEqual(broken_anchored.evaluate().status, RecoveryStatus.UNAVAILABLE)

    def test_03_explicit_state_handling_and_permission_denied(self):
        # UNCONFIGURED
        unconf = FileRecoveryManifestStore(None)
        self.assertEqual(unconf.evaluate().status, RecoveryStatus.UNCONFIGURED)

        # Configured but missing -> INVALID
        store = FileRecoveryManifestStore(
            self.manifest_path,
            hmac_key="test-only-hmac-key-for-prod-32bytes-01",
            environment="production",
        )
        self.assertEqual(store.evaluate().status, RecoveryStatus.INVALID)

        # Valid INACTIVE (active=False)
        store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Inactive test",
            active=False,
        )
        self.assertEqual(store.evaluate().status, RecoveryStatus.INACTIVE)

        # Valid INACTIVE (expired replay window)
        expired_rw = self.rp + timedelta(minutes=5)
        store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=expired_rw,
            reason="Expired window",
            active=True,
        )
        self.assertEqual(
            store.evaluate(now_utc=expired_rw + timedelta(seconds=1)).status,
            RecoveryStatus.INACTIVE,
        )

        # Permission denied / OSError -> UNAVAILABLE
        with patch.object(
            FileRecoveryManifestStore,
            "_load_bytes_and_manifest",
            side_effect=PermissionError("denied"),
        ):
            self.assertEqual(store.evaluate().status, RecoveryStatus.UNAVAILABLE)

    def test_04_filesystem_dir_fsync_cleanup_and_concurrent_publish(self):
        store = FileRecoveryManifestStore(
            self.manifest_path,
            hmac_key="test-only-hmac-key-for-prod-32bytes-01",
            anchor=LocalFileRecoverySequenceAnchor(self.anchor_path),
            environment="production",
        )
        with patch.object(recovery_mod, "_fsync_directory") as mock_dir_fsync:
            store.publish(
                recovery_point_utc=self.rp,
                replay_window_until_utc=self.rw,
                reason="Fsync check",
            )
        self.assertGreaterEqual(mock_dir_fsync.call_count, 1)
        self.assertEqual(stat.S_IMODE(self.manifest_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.anchor_path.stat().st_mode), 0o600)

        # Failed write cleanup
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.publish(
                    recovery_point_utc=self.rp,
                    replay_window_until_utc=self.rw,
                    reason="Failing write",
                )
        temp_leftovers = [
            p for p in self.root.iterdir() if p.name.startswith(".recovery_manifest")
        ]
        self.assertEqual(temp_leftovers, [])

        # Concurrent publication in temp dir
        barrier = threading.Barrier(4)

        def _pub(i: int):
            barrier.wait(timeout=5)
            return store.publish(
                recovery_point_utc=self.rp,
                replay_window_until_utc=self.rw,
                reason=f"Conc {i}",
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            res = [f.result() for f in [pool.submit(_pub, i) for i in range(4)]]
        self.assertEqual(len({m.sequence_number for m in res}), 4)


class PhaseE539310APIRecoveryStateTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_device_auth_rate_limiter()
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        self.db = self.SessionLocal()
        inst = Institute(
            name="Hardened Rec Inst",
            slug="hardened-rec-inst",
            email="hardened-rec@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.db.add(inst)
        self.db.flush()
        _, sec_hash = generate_secure_token()
        dev = Device(
            institute_id=inst.id,
            device_name="Gate",
            device_identifier="GATE-H1",
            credential_hash=sec_hash,
            credential_version=1,
            status="ACTIVE",
        )
        self.db.add(dev)
        self.db.commit()
        self.device_token = create_device_access_token(
            device_id=dev.id,
            institute_id=inst.id,
            credential_version=dev.credential_version,
        )

    def tearDown(self) -> None:
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()

    def test_05_device_me_and_ready_surface_states_safely(self):
        for bad_status in (RecoveryStatus.INVALID, RecoveryStatus.UNAVAILABLE):
            fake_state = recovery_mod.RecoveryState(
                status=bad_status, manifest=None, rollback_protection="unavailable"
            )
            with patch.object(
                device_auth_api, "evaluate_recovery_state", return_value=fake_state
            ), patch.object(app.main, "evaluate_recovery_state", return_value=fake_state):
                # Device auth & /device/me remain operational without leaking secrets
                st_me, body_me = _http_request(
                    "GET", "/api/v1/device/me", token=self.device_token
                )
                self.assertEqual(st_me, 200)
                self.assertEqual(body_me["recovery_status"], bad_status.value)
                self.assertIsNone(body_me["recovery_generation"])

                # /ready distinguishes invalid vs unavailable
                st_r, body_r = _http_request("GET", "/ready")
                self.assertEqual(st_r, 200)
                self.assertEqual(body_r["recovery_manifest"], bad_status.value)


if __name__ == "__main__":
    unittest.main()
