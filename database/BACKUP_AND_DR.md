# PostgreSQL Backup and Disaster Recovery Guide

## 1. Overview and RPO/RTO Limitations

`database/scripts/backup_postgres.sh` creates custom-format (`pg_dump --format=custom`), `age`-encrypted PostgreSQL backups with SHA-256 checksums and JSON metadata manifests.

- **Important RPO limitation:** Daily `pg_dump` backups alone **cannot recover every transaction committed after the most recent backup**. With a 24-hour backup cadence, the Recovery Point Objective (RPO) is up to 24 hours. Tighter RPO requires PostgreSQL WAL archiving / Point-in-Time Recovery (PITR).
- **Target RTO:** 30–60 minutes to provision a clean database, decrypt and restore the dump, verify the Alembic revision, and restart the backend.

## 2. Prerequisites

- PostgreSQL client tools (`pg_dump`, `psql`, `pg_restore`) matching or newer than the server version.
- [`age`](https://github.com/FiloSottile/age) file encryption tool (`age` binary on `PATH` or configured via `AGE_BIN`). The backup script refuses to run without `age` and will never fall back to unencrypted storage.
- `shasum` (macOS) or `sha256sum` (Linux) and `python3`.

## 3. Encryption Key Management and Rotation

1. Generate an `age` keypair on a secure offline/admin workstation (never beside the backups):
   ```bash
   age-keygen -o face_attendance_recovery.key
   chmod 600 face_attendance_recovery.key
   ```
2. Record the **public recipient** (`age1...`) for `AGE_RECIPIENT` on the backup host.
3. Store `face_attendance_recovery.key` (the private recovery identity) in a separate password manager, hardware vault, or KMS — **never** in the backup directory or repository.
4. **Key rotation:** Generate a new `age` keypair, update `AGE_RECIPIENT` (or `AGE_RECIPIENTS_FILE` to encrypt to both old and new recipients during transition), run a verified backup, and retain the old private key only until older backups encrypted under it age out.

## 4. Configuration

Use standard PostgreSQL `libpq` environment variables and a `0600` `~/.pgpass` file (never pass passwords on command-line arguments):

- `PGHOST` (e.g., `127.0.0.1`)
- `PGPORT` (e.g., `5432`)
- `PGUSER` (e.g., `postgres`)
- `PGDATABASE` (e.g., `face_attendance`)
- `PGPASSFILE` (e.g., `/path/to/.pgpass` with `0600` permissions)
- `BACKUP_DIR` (destination directory, created with `0700` permissions)
- `AGE_RECIPIENT` (public `age1...` recipient key) or `AGE_RECIPIENTS_FILE`
- `BACKUP_COMPRESS_LEVEL` (`0`–`9`, default `6`)
- `ENABLE_RETENTION_PRUNE` (`false` by default; pass `--prune` explicitly to enable)
- `RETENTION_DAILY` (`7`), `RETENTION_WEEKLY` (`4`), `RETENTION_MONTHLY` (`6`)

## 5. Manual Backup Execution

```bash
PGHOST=127.0.0.1 \
PGPORT=5432 \
PGUSER=postgres \
PGDATABASE=face_attendance \
PGPASSFILE=/path/to/.pgpass \
BACKUP_DIR=/secure/backups/face_attendance \
AGE_RECIPIENT=age1examplepublicrecipientkey \
./database/scripts/backup_postgres.sh
```

## 6. Verification

1. Verify the encrypted artifact checksum, decryption, and `pg_restore --list` without touching any database:
   ```bash
   ./database/scripts/verify_restore.sh \
     --backup-file /secure/backups/face_attendance/face_attendance_YYYYMMDD_HHMMSSZ.dump.age \
     --identity-file /secure/vault/face_attendance_recovery.key \
     --verify-only
   ```

## 7. Authorized Isolated Restore Drill

Never restore over `face_attendance` or `face_attendance_migration_test`. Create a fresh, empty disposable database first, run `verify_restore.sh` with `--confirm-isolated-restore`, and drop the disposable database afterward:

```bash
createdb -h 127.0.0.1 -p 5432 -U postgres face_attendance_restore_drill

PGHOST=127.0.0.1 \
PGPORT=5432 \
PGUSER=postgres \
PGPASSFILE=/path/to/.pgpass \
./database/scripts/verify_restore.sh \
  --backup-file /secure/backups/face_attendance/face_attendance_YYYYMMDD_HHMMSSZ.dump.age \
  --identity-file /secure/vault/face_attendance_recovery.key \
  --target-db face_attendance_restore_drill \
  --confirm-isolated-restore

dropdb -h 127.0.0.1 -p 5432 -U postgres face_attendance_restore_drill
```

## 8. Recovery Prerequisites and Offsite Storage

- **Application secrets:** Restoring PostgreSQL alone does not restore `backend/.env` (`SECRET_KEY`) or desktop OS Keychain secrets (`device_secret`, `db_key`). Back up `SECRET_KEY` separately in a secrets vault.
- **Offsite storage:** Replicate `BACKUP_DIR` (`*.dump.age`, `*.sha256`, `*.meta.json`) to an encrypted external drive or S3-compatible object storage with lifecycle/Object Lock policies. Never copy `face_attendance_recovery.key` to the same offsite location.

## 9. External Recovery Manifest (PITR Metadata)

The external recovery manifest (`RECOVERY_MANIFEST_PATH`) stores authoritative PITR recovery metadata outside PostgreSQL `PGDATA`.

### Key Provisioning and Rotation
- **Production requirement:** Configure an independent `RECOVERY_MANIFEST_HMAC_KEY` and `RECOVERY_MANIFEST_KEY_ID` (default `v1`). Production (`ENVIRONMENT=production`) rejects missing `RECOVERY_MANIFEST_HMAC_KEY` and never falls back to `SECRET_KEY`.
- **Key rotation:**
  1. Keep the old verification key in `RECOVERY_MANIFEST_VERIFY_KEYS` (e.g., `v1=<old_key>,v2=<new_key>`).
  2. Set `RECOVERY_MANIFEST_KEY_ID=v2` and `RECOVERY_MANIFEST_HMAC_KEY=<new_key>`.
  3. Existing `v1`-signed manifests continue verifying via `kid="v1"`; newly published manifests are signed with `v2`.
  4. Remove `v1` from `RECOVERY_MANIFEST_VERIFY_KEYS` only after publishing a `v2` manifest.

### Integrity vs. Rollback Protection & Anchor-First Publication Protocol
- **Integrity protection** (HMAC-SHA256) proves a manifest was signed with a known key (`>= 32` bytes required in production), **not** that it is the newest manifest.
- **Anchor-first publication sequence:**
  1. Load and validate current manifest and anchor.
  2. Construct the next manifest (`sequence_number`, `recovery_generation`).
  3. Sign the complete canonical manifest (`kid`, `hmac-sha256`).
  4. Compute the SHA-256 digest of the complete signed manifest bytes.
  5. **Reserve** `(sequence_number, recovery_generation, manifest_digest)` in `RecoverySequenceAnchor` (external CAS anchor in production; `LocalFileRecoverySequenceAnchor` for local dev only) **before** touching the manifest file.
  6. Atomically write the exact signed manifest (`mkstemp` + `fsync` + `os.replace` + directory `fsync`).
  7. Verify the published manifest on disk matches `manifest_digest` in the anchor.
  8. Commit the anchor reservation (`status = "committed"`).
- **Crash & retry semantics:**
  - *Anchor reservation fails or anchor unavailable:* Existing manifest is untouched.
  - *Anchor reservation succeeds, manifest write fails:* Anchor is ahead of disk (`status = "reserved"`). `evaluate_recovery_state()` returns `INVALID` (`pending_publication=True`) and never reports the old manifest as `ACTIVE`. Operator retries publishing the **exact same signed manifest** (`publish_signed_bytes`), which succeeds idempotently; retrying a different digest is rejected.
  - *Manifest write succeeds, crash before final commit:* Subsequent evaluation verifies the disk manifest's SHA-256 digest against the anchor's `manifest_digest` and recognizes the publication as consistent.
- **IMPORTANT LIMITATION (Not Production-Grade on Single Host):** `LocalFileRecoverySequenceAnchor` (`RECOVERY_ANCHOR_PATH`) is for single-host development/testing only. If both `RECOVERY_MANIFEST_PATH` and `RECOVERY_ANCHOR_PATH` reside on the same host/volume, a host snapshot restore rolls both back together. When no anchor is configured, `rollback_protection` is reported as `unavailable`. Multi-host production deployments require an external control-plane anchor supporting atomic compare-and-swap (CAS) reservation (e.g., KMS/SSM/DynamoDB/etcd/Object Lock).
- **Filesystem assumptions:** `FileRecoveryManifestStore` uses `os.fsync` (file + parent directory) and `fcntl.flock`; NFS/network filesystems and multi-host file locking are unsupported unless explicitly verified.

### Recovery State Meanings
- `unconfigured`: `RECOVERY_MANIFEST_PATH` is intentionally unset.
- `inactive`: Valid signed manifest with `active=false` or expired `replay_window_until_utc`.
- `active`: Valid signed manifest within its replay window (published on `/api/v1/device/me`).
- `invalid`: Configured manifest is missing, malformed, tampered, has an unknown `kid`, or failed anchor rollback verification.
- `unavailable`: Temporary storage/permission/anchor I/O failure.

### Durable Pending Staging & `--resume` Procedure
- **Pending file (`<manifest_path>.pending`):** Written with `0600` permissions, `os.fsync`, and parent-directory `fsync` *before* reserving the anchor. Contains only the signed JSON manifest (never HMAC keys or secrets). Existing `.pending` files are never overwritten silently.
- **`RESERVED` vs. `COMMITTED`:** Only a `COMMITTED` anchor matching the on-disk manifest digest can produce `active` or `inactive`. A `RESERVED` anchor always evaluates to `invalid` (`pending_publication=True`) and is never exposed on `/api/v1/device/me`.
- **Inspecting & resuming an interrupted publication:**
  ```bash
  PYTHONPATH=backend venv/bin/python -m app.core.recovery \
    --manifest-path /secure/recovery/recovery_manifest.json \
    --anchor-path /secure/recovery/recovery_anchor.json \
    --status

  PYTHONPATH=backend venv/bin/python -m app.core.recovery \
    --manifest-path /secure/recovery/recovery_manifest.json \
    --anchor-path /secure/recovery/recovery_anchor.json \
    --resume
  ```
- **Safe cleanup of orphaned `.pending` files:** Only remove `<manifest_path>.pending` automatically (via `--resume`) when the anchor is already `COMMITTED` and matches the `.pending` digest and on-disk manifest, or after verifying via `--status` that no `RESERVED` anchor depends on it (`pending_without_reservation`).

### Operator Procedure
```bash
PYTHONPATH=backend venv/bin/python -m app.core.recovery \
  --manifest-path /secure/recovery/recovery_manifest.json \
  --anchor-path /secure/recovery/recovery_anchor.json \
  --recovery-point-utc 2026-12-12T10:00:00Z \
  --replay-window-hours 168 \
  --reason "PITR restore to pre-incident snapshot" \
  --create-dir
```


## Attendance Acknowledgement Ledger (PITR Reconciliation Foundation)

### Purpose & Ledger Semantics
- Table: `device_attendance_acks` (Migration `d7e2f4a9c1b0`, depending on `c4d9e8a1b2f3`).
- Records a durable per-`(institute_id, client_event_id)` acknowledgement for every terminal device event outcome (`CREATED`, `DUPLICATE_EVENT`, `ALREADY_MARKED_TODAY`, `INVALID_STUDENT`, `INVALID_TIMESTAMP`) together with `device_id`, `student_id`, nullable `attendance_id`, `payload_digest` (canonical SHA-256 hex digest of `institute_id`, `device_id`, `client_event_id`, `student_id`, and normalized `device_event_time_utc`), and `ack_at_utc`.
- No biometric embeddings or raw images are stored in `device_attendance_acks`.

### Post-Commit Server Acknowledgement Timestamp (`server_ack_at_utc`)
- `POST /api/v1/device/attendance/batch` commits all event transactions and the batch `AuditLog`, then reads `SELECT clock_timestamp()` on PostgreSQL (falling back to Python UTC `datetime.now(timezone.utc)` on SQLite or if the post-commit clock read fails, so an already-committed batch is never failed).
- Because `server_ack_at_utc` is captured **after** `db.commit()` using `clock_timestamp()` (not `transaction_timestamp()` / `now()`), it is strictly monotonic with respect to commit visibility and safe for comparing against `recovery_point_utc` during future PITR reconciliation.

### Idempotency, Cross-Device Protection & Response-Loss Retries
- Retrying an identical event from the same `(institute_id, device_id)` returns the deterministic idempotent outcome (`DUPLICATE_EVENT` for `CREATED`, or the original terminal rejection `ALREADY_MARKED_TODAY`, `INVALID_STUDENT`, `INVALID_TIMESTAMP`) without creating duplicate `attendance` rows.
- Reusing a `client_event_id` with a different payload (e.g. different `student_id`, timestamp, or confidence) or from a **different `device_id`** within the same institute is rejected with `EVENT_ID_PAYLOAD_MISMATCH` (`success=false`) without mutating the original acknowledgement or attendance record.
- If a batch HTTP response is lost after server commit, retrying the same batch is safe: every previously committed event is resolved idempotently from `device_attendance_acks`.

### Partial Batch Behavior & PostgreSQL PITR Rollback Limitation
- Each event in `POST /api/v1/device/attendance/batch` is committed independently in `record_device_attendance_event()`; an invalid event (`INVALID_STUDENT`, `INVALID_TIMESTAMP`, `ALREADY_MARKED_TODAY`, `EVENT_ID_PAYLOAD_MISMATCH`) does not roll back valid `CREATED` events in the same batch.
- **PITR Limitation:** `device_attendance_acks` lives inside PostgreSQL alongside `attendance`. During a PostgreSQL PITR restore, both `attendance` and `device_attendance_acks` rows committed after `recovery_point_utc` are rolled back. Therefore, future reconciliation relies on comparing the desktop's persisted post-commit `server_ack_at_utc` against the external recovery manifest's `recovery_point_utc` (which survives PITR).


## End-to-End Reconciliation & Operator Runbook
- For the complete 9-step PITR attendance reconciliation workflow, desktop queue protection guarantees, and incident playbooks (corruption, deletion, credential compromise, lost device, extended offline, and post-restore mismatches), see [DISASTER_RECOVERY_RUNBOOK.md](./DISASTER_RECOVERY_RUNBOOK.md).
- Backend reconciliation endpoint: `POST /api/v1/device/attendance/reconcile` (implemented in `backend/app/api/device_sync.py`).
- Desktop reconciliation client: `AttendanceReconciliationService` (`desktop-app/services/attendance_reconciliation_service.py`).
