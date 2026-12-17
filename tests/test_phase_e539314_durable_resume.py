import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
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
from app.api.device_auth import reset_device_auth_rate_limiter
from app.core import recovery as recovery_mod
from app.core.auth import create_device_access_token
from app.core.recovery import (
    FileRecoveryManifestStore,
    LocalFileRecoverySequenceAnchor,
    RecoveryAnchorUnavailableError,
    RecoveryManifestError,
    RecoveryRollbackError,
    RecoveryStatus,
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


class PhaseE539314DurableResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.manifest_path = self.root / "recovery_manifest.json"
        self.pending_path = Path(f"{self.manifest_path}.pending")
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

    def test_01_reserved_never_active_and_not_exposed_on_device_me(self):
        reset_device_auth_rate_limiter()
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        SL = sessionmaker(autocommit=False, autoflush=False, bind=engine)

        def override_get_db():
            db = SL()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        db = SL()
        try:
            inst = Institute(
                name="Res Inst",
                slug="res-inst",
                email="res@example.invalid",
                timezone="UTC",
                status="APPROVED",
            )
            db.add(inst)
            db.flush()
            _, sec_hash = generate_secure_token()
            dev = Device(
                institute_id=inst.id,
                device_name="Res Gate",
                device_identifier="RES-GATE-1",
                credential_hash=sec_hash,
                credential_version=1,
                status="ACTIVE",
            )
            db.add(dev)
            db.commit()
            tok = create_device_access_token(
                device_id=dev.id,
                institute_id=inst.id,
                credential_version=dev.credential_version,
            )

            anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
            store = self._make_store(anchor=anchor)
            with patch.object(anchor, "commit_anchor", side_effect=RuntimeError("crash before commit")):
                with self.assertRaises(RuntimeError):
                    store.publish(
                        recovery_point_utc=self.rp,
                        replay_window_until_utc=self.rw,
                        reason="Crash before commit",
                    )

            # Even though manifest matches RESERVED anchor, evaluate() MUST return INVALID
            st_eval = store.evaluate()
            self.assertEqual(st_eval.status, RecoveryStatus.INVALID)
            self.assertTrue(st_eval.pending_publication)

            with patch.object(
                recovery_mod, "get_default_manifest_store", return_value=store
            ):
                st_me, body_me = _http_request("GET", "/api/v1/device/me", token=tok)
                self.assertEqual(st_me, 200)
                self.assertEqual(body_me["recovery_status"], "invalid")
                self.assertIsNone(body_me["recovery_generation"])
                self.assertIsNone(body_me["recovery_point_utc"])

                st_r, body_r = _http_request("GET", "/ready")
                self.assertEqual(st_r, 200)
                self.assertEqual(body_r["recovery_manifest"], "invalid")
        finally:
            db.close()
            app.main.app.dependency_overrides.clear()
            engine.dispose()

    def test_02_durable_pending_file_permissions_no_overwrite_and_diagnostics(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)

        # Fail manifest write after .pending + reservation
        with patch.object(
            store, "_write_manifest_bytes_atomically", side_effect=OSError("disk error")
        ):
            with self.assertRaises(OSError):
                store.publish(
                    recovery_point_utc=self.rp,
                    replay_window_until_utc=self.rw,
                    reason="Staged pending",
                )

        self.assertTrue(self.pending_path.exists())
        self.assertEqual(stat.S_IMODE(self.pending_path.stat().st_mode), 0o600)
        pending_text = self.pending_path.read_text(encoding="utf-8")
        self.assertNotIn(self.key_v1, pending_text)

        st = store.evaluate()
        self.assertEqual(st.status, RecoveryStatus.INVALID)
        self.assertTrue(st.pending_publication)
        self.assertEqual(st.pending_diagnostic, "reserved_with_pending")

        # Existing .pending must NOT be overwritten silently by a new publish
        with self.assertRaises(RecoveryManifestError):
            store.publish(
                recovery_point_utc=self.rp,
                replay_window_until_utc=self.rw,
                reason="New attempt",
            )
        self.assertEqual(self.pending_path.read_text(encoding="utf-8"), pending_text)

    def test_03_resume_validation_rejects_tampered_unknown_kid_and_preserves_on_anchor_error(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        with patch.object(
            store, "_write_manifest_bytes_atomically", side_effect=OSError("disk error")
        ):
            with self.assertRaises(OSError):
                store.publish(
                    recovery_point_utc=self.rp,
                    replay_window_until_utc=self.rw,
                    reason="Pending",
                )
        original_pending = self.pending_path.read_bytes()

        # Anchor unavailable preserves .pending
        with patch.object(
            anchor, "read_anchor", side_effect=RecoveryAnchorUnavailableError("down")
        ):
            with self.assertRaises(RecoveryAnchorUnavailableError):
                store.resume()
        self.assertTrue(self.pending_path.exists())

        # Unknown kid rejected
        store_other_kid = self._make_store(anchor=anchor, key_id="v2", hmac_key=self.key_v2)
        with self.assertRaises(RecoveryManifestError):
            store_other_kid.resume()

        # Tampered .pending signature/digest rejected
        tampered = json.loads(original_pending.decode("utf-8"))
        tampered["reason"] = "Tampered"
        self.pending_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            store.resume()

        # Restore exact original .pending -> resume succeeds and cleans up .pending
        self.pending_path.write_bytes(original_pending)
        resumed = store.resume()
        self.assertEqual(resumed.sequence_number, 1)
        self.assertFalse(self.pending_path.exists())
        self.assertEqual(store.evaluate().status, RecoveryStatus.ACTIVE)

    def test_04_stale_pending_cleanup_when_already_committed(self):
        anchor = LocalFileRecoverySequenceAnchor(self.anchor_path)
        store = self._make_store(anchor=anchor)
        m = store.publish(
            recovery_point_utc=self.rp,
            replay_window_until_utc=self.rw,
            reason="Committed",
        )
        # Simulate crash right before .pending unlink
        self.pending_path.write_bytes(self.manifest_path.read_bytes())
        st = store.evaluate()
        self.assertEqual(st.status, RecoveryStatus.ACTIVE)
        self.assertEqual(st.pending_diagnostic, "committed_with_stale_pending")

        resumed = store.resume()
        self.assertEqual(resumed.recovery_generation, m.recovery_generation)
        self.assertFalse(self.pending_path.exists())
        self.assertEqual(store.evaluate().pending_diagnostic, "none")

    def test_05_real_subprocess_crash_after_reservation_and_cli_resume(self):
        env = dict(os.environ)
        env["ENVIRONMENT"] = "production"
        env["RECOVERY_MANIFEST_HMAC_KEY"] = self.key_v1
        env["RECOVERY_MANIFEST_KEY_ID"] = "v1"
        env["PYTHONPATH"] = str(BACKEND_DIR)

        # Subprocess 1: start publication and terminate abruptly after anchor reservation
        crash_script = (
            "import os\n"
            "from datetime import datetime, timedelta, timezone\n"
            "from pathlib import Path\n"
            "from app.core.recovery import FileRecoveryManifestStore, LocalFileRecoverySequenceAnchor\n"
            f"anchor = LocalFileRecoverySequenceAnchor(Path({str(self.anchor_path)!r}))\n"
            f"store = FileRecoveryManifestStore(Path({str(self.manifest_path)!r}), hmac_key={self.key_v1!r}, anchor=anchor, environment='production')\n"
            "orig_write = store._write_manifest_bytes_atomically\n"
            "def crash_write(_data):\n"
            "    os._exit(42)\n"
            "store._write_manifest_bytes_atomically = crash_write\n"
            "rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)\n"
            "store.publish(recovery_point_utc=rp, replay_window_until_utc=datetime.now(timezone.utc) + timedelta(days=7), reason='Subprocess crash')\n"
        )
        p1 = subprocess.run([sys.executable, "-c", crash_script], env=env, capture_output=True, text=True)
        self.assertEqual(p1.returncode, 42)
        self.assertTrue(self.pending_path.exists())
        self.assertFalse(self.manifest_path.exists())
        pending_data = json.loads(self.pending_path.read_text(encoding="utf-8"))

        # Subprocess 2: resume using CLI `--resume`
        p2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.core.recovery",
                "--manifest-path",
                str(self.manifest_path),
                "--anchor-path",
                str(self.anchor_path),
                "--resume",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertFalse(self.pending_path.exists())
        self.assertTrue(self.manifest_path.exists())

        # Exact same generation, sequence, timestamp, and signature committed
        final_data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(final_data, pending_data)


if __name__ == "__main__":
    unittest.main()
