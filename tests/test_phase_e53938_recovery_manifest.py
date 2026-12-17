import asyncio
import json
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
from app.api.auth import reset_login_rate_limiter
from app.api.device_auth import reset_device_auth_rate_limiter
from app.core.auth import TOKEN_SCOPE_TENANT, create_access_token, create_device_access_token
from app.core.recovery import (
    FileRecoveryManifestStore,
    RecoveryManifestError,
    RecoveryRollbackError,
    RecoveryState,
    RecoveryStatus,
    get_recovery_metadata_safe,
)
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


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


class PhaseE53938RecoveryManifestUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.manifest_path = Path(self.tmp_dir.name) / "recovery_manifest.json"
        self.test_key = "test-only-hmac-key-for-e53938"
        self.store = FileRecoveryManifestStore(
            self.manifest_path, hmac_key=self.test_key
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01_inactive_when_missing_or_unconfigured(self):
        self.assertIsNone(self.store.load())
        unconfigured = FileRecoveryManifestStore(None, hmac_key=self.test_key)
        self.assertIsNone(unconfigured.load())
        self.assertIsNone(get_recovery_metadata_safe(unconfigured))

    def test_02_valid_publish_load_permissions_and_atomic_update(self):
        rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        rw = rp + timedelta(days=7)
        published = self.store.publish(
            recovery_point_utc=rp,
            replay_window_until_utc=rw,
            reason="PITR drill test",
        )
        self.assertEqual(published.schema_version, 1)
        self.assertEqual(published.sequence_number, 1)
        self.assertEqual(stat.S_IMODE(self.manifest_path.stat().st_mode), 0o600)

        loaded = self.store.load()
        self.assertEqual(loaded, published)

        # No leftover temp files
        tmp_leftovers = [
            p for p in Path(self.tmp_dir.name).iterdir() if p.name.startswith(".recovery_manifest")
        ]
        self.assertEqual(tmp_leftovers, [])

    def test_03_malformed_json_unsupported_version_invalid_timestamps_missing_integrity_and_tampering(self):
        rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        rw = rp + timedelta(days=7)
        self.store.publish(
            recovery_point_utc=rp,
            replay_window_until_utc=rw,
            reason="Valid base",
        )
        valid_json = json.loads(self.manifest_path.read_text(encoding="utf-8"))

        # Tampered manifest -> rejected
        tampered = dict(valid_json)
        tampered["reason"] = "Tampered reason"
        self.manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            self.store.load()
        # Safe reader fails closed/inactive without raising
        self.assertIsNone(get_recovery_metadata_safe(self.store))

        # Missing integrity
        no_int = {k: v for k, v in valid_json.items() if k != "integrity"}
        self.manifest_path.write_text(json.dumps(no_int), encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            self.store.load()

        # Unsupported schema version
        bad_ver = dict(valid_json, schema_version=99)
        self.manifest_path.write_text(json.dumps(bad_ver), encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            self.store.load()

        # Invalid / naive timestamps
        bad_ts = dict(valid_json, recovery_point_utc="2026-12-12T10:00:00")
        self.manifest_path.write_text(json.dumps(bad_ts), encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            self.store.load()

        # Malformed JSON
        self.manifest_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(RecoveryManifestError):
            self.store.load()

    def test_04_older_generation_rollback_rejected(self):
        rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        rw = rp + timedelta(days=7)
        m1 = self.store.publish(
            recovery_point_utc=rp,
            replay_window_until_utc=rw,
            reason="Gen 1",
            sequence_number=2,
        )
        # Same or lower sequence number rejected
        for bad_seq in (1, 2):
            with self.assertRaises(RecoveryRollbackError):
                self.store.publish(
                    recovery_point_utc=rp,
                    replay_window_until_utc=rw,
                    reason="Rollback attempt",
                    sequence_number=bad_seq,
                )
        # Reusing existing generation UUID rejected
        with self.assertRaises(RecoveryRollbackError):
            self.store.publish(
                recovery_point_utc=rp,
                replay_window_until_utc=rw,
                reason="Reuse generation",
                recovery_generation=m1.recovery_generation,
                sequence_number=3,
            )

    def test_05_concurrent_manifest_updates_serialized(self):
        rp = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        rw = rp + timedelta(days=7)
        barrier = threading.Barrier(6)

        def _publish(idx: int):
            barrier.wait(timeout=5)
            return self.store.publish(
                recovery_point_utc=rp,
                replay_window_until_utc=rw,
                reason=f"Concurrent update {idx}",
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = [f.result() for f in [pool.submit(_publish, i) for i in range(6)]]

        seqs = sorted(m.sequence_number for m in results)
        self.assertEqual(seqs, [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.store.load().sequence_number, 6)


class PhaseE53938DeviceMeRecoveryAPITests(unittest.TestCase):
    def setUp(self) -> None:
        reset_login_rate_limiter()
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
            name="Rec Manifest Inst",
            slug="rec-manifest-inst",
            email="rec-manifest@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.db.add(inst)
        self.db.flush()

        user = User(
            name="Admin",
            email="admin@recmanifest.test",
            password_hash=hash_password("Pass123!"),
            is_active=True,
            token_version=1,
        )
        self.db.add(user)
        self.db.flush()
        self.db.add(
            InstituteMembership(
                user_id=user.id,
                institute_id=inst.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
        )
        _, sec_hash = generate_secure_token()
        dev = Device(
            institute_id=inst.id,
            device_name="Manifest Gate",
            device_identifier="MAN-GATE-1",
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
        self.human_token = create_access_token(
            subject=str(user.id),
            token_version=user.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=inst.id,
        )
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.manifest_path = Path(self.tmp_dir.name) / "manifest.json"
        self.store = FileRecoveryManifestStore(
            self.manifest_path, hmac_key="api-test-hmac-key"
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()

    def test_06_device_me_inactive_and_active_manifest_and_auth_guards(self):
        # Unauthenticated & human JWT rejected
        st_unauth, _ = _http_request("GET", "/api/v1/device/me")
        self.assertIn(st_unauth, (401, 403))
        st_human, _ = _http_request("GET", "/api/v1/device/me", token=self.human_token)
        self.assertEqual(st_human, 401)

        # Inactive manifest -> None fields, normal operation preserved
        with patch.object(
            device_auth_api,
            "evaluate_recovery_state",
            return_value=RecoveryState(status=RecoveryStatus.UNCONFIGURED),
        ):
            st, body = _http_request("GET", "/api/v1/device/me", token=self.device_token)
        self.assertEqual(st, 200)
        self.assertIsNone(body["recovery_generation"])
        self.assertIsNone(body["recovery_point_utc"])
        self.assertIsNone(body["replay_window_until_utc"])

        # Active manifest -> recovery metadata published
        rp = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
        rw = rp + timedelta(days=7)
        published = self.store.publish(
            recovery_point_utc=rp,
            replay_window_until_utc=rw,
            reason="PITR cutover",
        )
        with patch.object(
            device_auth_api,
            "evaluate_recovery_state",
            return_value=RecoveryState(status=RecoveryStatus.ACTIVE, manifest=published),
        ):
            st2, body2 = _http_request("GET", "/api/v1/device/me", token=self.device_token)
        self.assertEqual(st2, 200)
        self.assertEqual(body2["recovery_generation"], published.recovery_generation)
        self.assertIsNotNone(body2["recovery_point_utc"])
        self.assertIsNotNone(body2["replay_window_until_utc"])


if __name__ == "__main__":
    unittest.main()
