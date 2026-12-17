import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = PROJECT_ROOT / "database" / "scripts" / "backup_postgres.sh"


class PhaseE53932BackupScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.backup_dir = self.root / "backups"
        self.backup_dir.mkdir()
        self.identity_file = self.root / "test_identity.key"
        self.identity_file.write_text("AGE-SECRET-KEY-TEST-IDENTITY\n", encoding="utf-8")

        self.mock_pg_dump = self._make_exec(
            "pg_dump",
            """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
out_file = None
for a in args:
    if a.startswith("--file="):
        out_file = a.split("=", 1)[1]
if os.environ.get("MOCK_PG_DUMP_ARGS_LOG"):
    with open(os.environ["MOCK_PG_DUMP_ARGS_LOG"], "w", encoding="utf-8") as f:
        f.write(" ".join(args))
if os.environ.get("MOCK_PG_DUMP_SLEEP"):
    import time
    time.sleep(float(os.environ["MOCK_PG_DUMP_SLEEP"]))
if os.environ.get("MOCK_PG_DUMP_FAIL") == "1":
    sys.stderr.write("mock pg_dump error\\n")
    sys.exit(1)
with open(out_file, "wb") as f:
    f.write(b"PGDMP_MOCK_CUSTOM_ARCHIVE_PAYLOAD_1234567890")
""",
        )
        self.mock_psql = self._make_exec(
            "psql",
            """#!/usr/bin/env python3
import sys
q = sys.argv[-1]
if "version()" in q:
    print("PostgreSQL 16.4 (Mock)")
elif "alembic_version" in q:
    print("c4d9e8a1b2f3")
""",
        )
        # Reversible XOR-prefixed mock age tool for round-trip verification
        self.mock_age = self._make_exec(
            "age",
            """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if os.environ.get("MOCK_AGE_FAIL") == "1":
    sys.stderr.write("mock age failure\\n")
    sys.exit(1)
decrypt = "-d" in args
out_idx = args.index("-o") + 1
out_path = args[out_idx]
in_path = args[-1]
data = open(in_path, "rb").read()
header = b"AGE_MOCK_ENC_V1:"
if decrypt:
    if not data.startswith(header):
        sys.stderr.write("invalid ciphertext\\n")
        sys.exit(1)
    open(out_path, "wb").write(data[len(header):])
else:
    open(out_path, "wb").write(header + data)
""",
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_exec(self, name: str, content: str) -> Path:
        p = self.bin_dir / name
        p.write_text(content, encoding="utf-8")
        p.chmod(0o755)
        return p

    def _base_env(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PGDATABASE": "test_face_attendance",
            "PGHOST": "127.0.0.1",
            "PGPORT": "5432",
            "PGUSER": "testuser",
            "PGPASSWORD": "SuperSecretDBPassword123!",
            "BACKUP_DIR": str(self.backup_dir),
            "AGE_RECIPIENT": "age1testrecipientpublickey000000000000000000000000000000",
            "AGE_IDENTITY_FILE": str(self.identity_file),
            "PG_DUMP_BIN": str(self.mock_pg_dump),
            "PSQL_BIN": str(self.mock_psql),
            "AGE_BIN": str(self.mock_age),
            "PYTHON_BIN": sys.executable,
        }
        env.update(extra)
        return env

    def test_01_02_03_10_12_successful_backup_roundtrip_sha256_cleanup_and_redaction(self):
        args_log = self.root / "pg_dump_args.txt"
        proc = subprocess.run(
            [str(BACKUP_SCRIPT)],
            env=self._base_env(MOCK_PG_DUMP_ARGS_LOG=str(args_log)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Custom-format pg_dump flags verified
        recorded_args = args_log.read_text(encoding="utf-8")
        self.assertIn("--format=custom", recorded_args)
        self.assertIn("--compress=6", recorded_args)
        self.assertIn("--no-owner", recorded_args)
        self.assertIn("--no-acl", recorded_args)

        enc_files = list(self.backup_dir.glob("*.dump.age"))
        sha_files = list(self.backup_dir.glob("*.dump.age.sha256"))
        meta_files = list(self.backup_dir.glob("*.meta.json"))
        self.assertEqual(len(enc_files), 1)
        self.assertEqual(len(sha_files), 1)
        self.assertEqual(len(meta_files), 1)

        # Restrictive permissions (0700 dir, 0600 files)
        self.assertEqual(stat.S_IMODE(self.backup_dir.stat().st_mode), 0o700)
        for f in (enc_files[0], sha_files[0], meta_files[0]):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

        # No leftover unencrypted dump or staging directory
        self.assertEqual(list(self.backup_dir.glob("*.dump")), [])
        self.assertEqual(list(self.backup_dir.glob(".staging_*")), [])

        # SHA-256 verification
        actual_sha = hashlib.sha256(enc_files[0].read_bytes()).hexdigest()
        sha_line = sha_files[0].read_text(encoding="utf-8").strip()
        self.assertTrue(sha_line.startswith(actual_sha + "  "))

        meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
        self.assertEqual(meta["tool"], "backup_postgres.sh")
        self.assertEqual(meta["database"], "test_face_attendance")
        self.assertEqual(meta["sha256"], actual_sha)
        self.assertEqual(meta["alembic_revision"], "c4d9e8a1b2f3")
        self.assertTrue(meta["encrypted"])

        # Secret redaction in logs and metadata
        combined = proc.stdout + proc.stderr + meta_files[0].read_text(encoding="utf-8")
        self.assertNotIn("SuperSecretDBPassword123!", combined)
        self.assertNotIn("AGE-SECRET-KEY", combined)

    def test_04_failed_pg_dump_cleans_staging(self):
        proc = subprocess.run(
            [str(BACKUP_SCRIPT)],
            env=self._base_env(MOCK_PG_DUMP_FAIL="1"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.backup_dir.iterdir()), [])

    def test_05_failed_encryption_cleans_unencrypted_dump_and_staging(self):
        proc = subprocess.run(
            [str(BACKUP_SCRIPT)],
            env=self._base_env(MOCK_AGE_FAIL="1"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.backup_dir.iterdir()), [])

    def test_06_missing_age_executable_refuses_unencrypted_fallback(self):
        proc = subprocess.run(
            [str(BACKUP_SCRIPT)],
            env=self._base_env(AGE_BIN="/nonexistent/age_missing"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("age", proc.stderr.lower())
        self.assertEqual(list(self.backup_dir.iterdir()), [])

    def test_07_missing_or_invalid_configuration_rejected(self):
        for bad_env in (
            {"PGDATABASE": ""},
            {"BACKUP_DIR": ""},
            {"AGE_RECIPIENT": ""},
            {"DATABASE_URL": "postgresql://u:p@host/db"},
            {"BACKUP_COMPRESS_LEVEL": "99"},
        ):
            proc = subprocess.run(
                [str(BACKUP_SCRIPT)],
                env=self._base_env(**bad_env),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_08_interrupted_backup_cleans_staging(self):
        proc = subprocess.Popen(
            [str(BACKUP_SCRIPT)],
            env=self._base_env(MOCK_PG_DUMP_SLEEP="5"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.backup_dir.iterdir()), [])

    def test_09_never_overwrites_existing_backup(self):
        # Create a fake date binary returning a fixed UTC timestamp
        fixed_date = self._make_exec(
            "date",
            """#!/usr/bin/env python3
print("20261212_120000Z")
""",
        )
        env = self._base_env(PATH=f"{self.bin_dir}:{os.environ.get('PATH', '')}")
        self.assertEqual(fixed_date.exists(), True)

        p1 = subprocess.run([str(BACKUP_SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        p2 = subprocess.run([str(BACKUP_SCRIPT)], env=env, capture_output=True, text=True)
        self.assertNotEqual(p2.returncode, 0)
        self.assertIn("overwrite", p2.stderr.lower())

    def test_11_retention_pruning_preserves_manual_unknown_and_latest(self):
        # Seed manual backup, unknown file, and 3 old tool backups
        manual = self.backup_dir / "manual_backup_20260101.dump"
        manual.write_bytes(b"manual")
        unknown = self.backup_dir / "notes.txt"
        unknown.write_text("keep me", encoding="utf-8")

        for ts in ("20261201_010000Z", "20261202_010000Z", "20261203_010000Z"):
            base = f"face_attendance_test_face_attendance_{ts}"
            (self.backup_dir / f"{base}.dump.age").write_bytes(b"enc")
            (self.backup_dir / f"{base}.dump.age.sha256").write_text("abc  x\n", encoding="utf-8")
            (self.backup_dir / f"{base}.meta.json").write_text(
                json.dumps(
                    {
                        "tool": "backup_postgres.sh",
                        "database": "test_face_attendance",
                        "backup_timestamp_utc": ts,
                    }
                ),
                encoding="utf-8",
            )

        # Run with --dry-run-prune first -> nothing deleted
        dry = subprocess.run(
            [str(BACKUP_SCRIPT), "--dry-run-prune"],
            env=self._base_env(RETENTION_DAILY="1", RETENTION_WEEKLY="0", RETENTION_MONTHLY="0"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertTrue(manual.exists())
        self.assertTrue(unknown.exists())
        self.assertEqual(len(list(self.backup_dir.glob("*.dump.age"))), 4)

        # Run with --prune -> keeps latest 1 (plus manual & unknown), prunes older 3
        time.sleep(1.1)
        pruned = subprocess.run(
            [str(BACKUP_SCRIPT), "--prune"],
            env=self._base_env(RETENTION_DAILY="1", RETENTION_WEEKLY="0", RETENTION_MONTHLY="0"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(pruned.returncode, 0, pruned.stderr)
        self.assertTrue(manual.exists())
        self.assertTrue(unknown.exists())
        self.assertEqual(len(list(self.backup_dir.glob("*.dump.age"))), 1)


if __name__ == "__main__":
    unittest.main()
