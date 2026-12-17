import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = PROJECT_ROOT / "database" / "scripts" / "verify_restore.sh"


class PhaseE53933RestoreVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.staging_probe_dir = self.root / "tmp_probe"
        self.staging_probe_dir.mkdir()

        self.raw_payload = b"PGDMP_MOCK_CUSTOM_ARCHIVE_VALID_123456"
        self.enc_payload = b"AGE_MOCK_ENC_V1:" + self.raw_payload
        self.raw_sha = hashlib.sha256(self.raw_payload).hexdigest()
        self.enc_sha = hashlib.sha256(self.enc_payload).hexdigest()

        self.backup_file = self.root / "face_attendance_test_20261212_010000Z.dump.age"
        self.backup_file.write_bytes(self.enc_payload)
        self.sha_file = self.root / "face_attendance_test_20261212_010000Z.dump.age.sha256"
        self.sha_file.write_text(f"{self.enc_sha}  {self.backup_file.name}\n", encoding="utf-8")
        self.meta_file = self.root / "face_attendance_test_20261212_010000Z.meta.json"
        self.meta_file.write_text(
            json.dumps(
                {
                    "tool": "backup_postgres.sh",
                    "schema_version": 1,
                    "backup_timestamp_utc": "20261212_010000Z",
                    "database": "test_db",
                    "backup_size_bytes": len(self.enc_payload),
                    "sha256": self.enc_sha,
                    "raw_sha256": self.raw_sha,
                    "encrypted": True,
                }
            ),
            encoding="utf-8",
        )
        self.identity_file = self.root / "recovery.key"
        self.identity_file.write_text("AGE-SECRET-KEY-TEST\n", encoding="utf-8")

        self.mock_age = self._make_exec(
            "age",
            """#!/usr/bin/env python3
import os, sys
if os.environ.get("MOCK_AGE_FAIL") == "1":
    sys.stderr.write("decryption failed\\n")
    sys.exit(1)
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
in_path = args[-1]
data = open(in_path, "rb").read()
header = b"AGE_MOCK_ENC_V1:"
if not data.startswith(header):
    sys.stderr.write("bad header\\n")
    sys.exit(1)
open(out_path, "wb").write(data[len(header):])
""",
        )
        self.mock_pg_restore = self._make_exec(
            "pg_restore",
            """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if "--list" in args and os.environ.get("MOCK_ARCHIVE_INVALID") == "1":
    sys.stderr.write("invalid custom archive\\n")
    sys.exit(1)
if "--exit-on-error" in args and os.environ.get("MOCK_RESTORE_FAIL") == "1":
    sys.stderr.write("restore error\\n")
    sys.exit(1)
print("MOCK_PG_RESTORE_OK")
""",
        )
        self.mock_psql = self._make_exec(
            "psql",
            """#!/usr/bin/env python3
import os, sys
q = sys.argv[-1]
if "DROP DATABASE" in q.upper():
    with open(os.environ["MOCK_PSQL_LOG"], "a", encoding="utf-8") as f:
        f.write("DROP_DETECTED\\n")
if "current_database()" in q:
    print(os.environ.get("MOCK_CURRENT_DB", "isolated_restore_test"))
elif "information_schema.tables" in q:
    print(os.environ.get("MOCK_EXISTING_TABLES", "0"))
elif "alembic_version" in q:
    print("c4d9e8a1b2f3")
elif "pg_constraint" in q:
    print("25")
elif "pg_indexes" in q:
    print("18")
elif "to_regclass" in q:
    print("t")
elif "SELECT count(*) FROM" in q:
    print("4")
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
            "TMPDIR": str(self.staging_probe_dir),
            "AGE_BIN": str(self.mock_age),
            "PG_RESTORE_BIN": str(self.mock_pg_restore),
            "PSQL_BIN": str(self.mock_psql),
            "PYTHON_BIN": sys.executable,
            "MOCK_PSQL_LOG": str(self.root / "psql.log"),
        }
        env.update(extra)
        return env

    def test_01_valid_verify_only_and_plaintext_cleanup(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--verify-only",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("verify-only mode", proc.stdout)
        # Temporary plaintext files cleaned up
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])

    def test_02_invalid_checksum_rejected(self):
        self.sha_file.write_text("0" * 64 + "  bad\n", encoding="utf-8")
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--verify-only",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("sha-256", proc.stderr.lower())

    def test_03_invalid_manifest_rejected(self):
        self.meta_file.write_text('{"tool": "unknown"}', encoding="utf-8")
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--verify-only",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("manifest", proc.stderr.lower())

    def test_04_missing_age_identity_rejected(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.root / "missing.key"),
                "--verify-only",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_05_failed_decryption_cleans_temp(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--verify-only",
            ],
            env=self._base_env(MOCK_AGE_FAIL="1"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])

    def test_06_invalid_pg_archive_rejected_and_cleaned(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--verify-only",
            ],
            env=self._base_env(MOCK_ARCHIVE_INVALID="1"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])

    def test_07_production_database_target_rejected(self):
        for protected in ("face_attendance", "face_attendance_migration_test", "postgres"):
            proc = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--backup-file",
                    str(self.backup_file),
                    "--identity-file",
                    str(self.identity_file),
                    "--target-db",
                    protected,
                    "--confirm-isolated-restore",
                ],
                env=self._base_env(),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("protected/production", proc.stderr.lower())

    def test_08_missing_explicit_confirmation_rejected(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--target-db",
                "isolated_restore_test",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--confirm-isolated-restore", proc.stderr)

    def test_09_existing_nonempty_database_protected(self):
        proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--target-db",
                "isolated_restore_test",
                "--confirm-isolated-restore",
            ],
            env=self._base_env(MOCK_EXISTING_TABLES="5"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not empty", proc.stderr.lower())
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])

    def test_10_11_12_successful_isolated_restore_and_failed_restore_cleanup(self):
        # Successful isolated restore
        ok_proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--target-db",
                "isolated_restore_test",
                "--confirm-isolated-restore",
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertIn("Restore verification passed", ok_proc.stdout)
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])
        psql_log = self.root / "psql.log"
        if psql_log.exists():
            self.assertNotIn("DROP_DETECTED", psql_log.read_text(encoding="utf-8"))

        # Failed pg_restore --exit-on-error cleans up temporary plaintext
        fail_proc = subprocess.run(
            [
                str(VERIFY_SCRIPT),
                "--backup-file",
                str(self.backup_file),
                "--identity-file",
                str(self.identity_file),
                "--target-db",
                "isolated_restore_test",
                "--confirm-isolated-restore",
            ],
            env=self._base_env(MOCK_RESTORE_FAIL="1"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(fail_proc.returncode, 0)
        self.assertEqual(list(self.staging_probe_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
