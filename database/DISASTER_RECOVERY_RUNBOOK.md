# Face Attendance SaaS — Disaster Recovery Runbook

> **Scope & Status:** This runbook integrates the implemented backup scripts (`database/scripts/backup_postgres.sh`, `database/scripts/verify_restore.sh`), external recovery manifest (`backend/app/core/recovery.py`), acknowledgement ledger (`device_attendance_acks`), and desktop reconciliation (`POST /api/v1/device/attendance/reconcile` + `AttendanceReconciliationService`).  
> **Local Development Notice:** `age` is not installed locally and the local development PostgreSQL instance does not have production WAL archiving configured; do not treat local dev as PITR-enabled.

---

## 1. PostgreSQL Backup & PITR Architecture

### `pg_dump` vs. Point-in-Time Recovery (PITR)
- **`pg_dump --format=custom` (`backup_postgres.sh`)**: Logical snapshot at a single point in time. Encrypted with `age`, verified via SHA-256 (`.sha256`) and `.meta.json` (timestamps, database name, schema/Alembic revision), with GFS retention (`7` daily, `4` weekly, `6` monthly) and off-site replication. **RPO is up to 24 hours.**
- **PITR (Physical Base Backup + Continuous WAL Archiving)**: Continuous WAL segments shipped to encrypted off-site storage (or managed PostgreSQL automated PITR). Allows restoring to a specific `recovery_target_time` (`recovery_point_utc`) with **RPO of seconds to minutes**.
- **Failure Alerting**: Cron/systemd/scheduler wrappers must alert on any non-zero exit code from `backup_postgres.sh` or `verify_restore.sh --verify-only`, and monitor backup age & disk usage.

---

## 2. Recovery Manifest & External Sequence Anchor

- **Integrity**: Signed with dedicated `RECOVERY_MANIFEST_HMAC_KEY` + `kid` (`RECOVERY_MANIFEST_KEY_ID`). Key rotation uses `RECOVERY_MANIFEST_VERIFY_KEYS`.
- **Rollback Protection**: `RecoverySequenceAnchor` enforces monotonic `sequence_number` and `RESERVED` → `COMMITTED` two-phase publication.
  - **Dev-only**: `LocalFileRecoverySequenceAnchor` (`RECOVERY_ANCHOR_PATH` on local disk).
  - **Production**: External atomic CAS store (e.g., KMS/SSM/DynamoDB/etcd/S3 Object Lock) outside PGDATA and separate from the DB host.
- **Crash Recovery**: Inspect with `python -m app.core.recovery --status` and resume interrupted publications with `--resume` using the `.pending` signed bytes.

---

## 3. End-to-End Attendance Reconciliation Sequence (9 Steps)

1. **Identify recovery point**: Record the exact `recovery_point_utc` of the restored PostgreSQL cluster.
2. **Establish recovery generation**: Generate a new UUID `recovery_generation` and replay window (`replay_window_until_utc`, e.g., 7 days).
3. **Publish & verify manifest**: Run the recovery CLI (anchor-first reserve → atomic write → verify → commit). Confirm `GET /api/v1/device/me` exposes `recovery_status="active"`.
4. **Authenticate each device**: Desktop kiosks obtain a valid device JWT via `/api/v1/device/auth/token` and poll `/api/v1/device/me`.
5. **Discover eligible events**: Desktop captures `upper_bound_seq = MAX(local_seq)` once per generation and selects `SYNCED` rows up to `upper_bound_seq` where `synced_at_utc` is `NULL`, unparseable, or `>= recovery_point_utc - 60s`.
6. **Replay with original IDs**: Desktop sends bounded batches (max `100`) to `POST /api/v1/device/attendance/reconcile` with original `client_event_id`s (never new UUIDs).
7. **Apply results without duplication**:
   - **Already present in restored DB** → `DUPLICATE_EVENT` (or `DeviceAttendanceAck` backfill if identity matches).
   - **Lost to PITR & restored** → `CREATED` (new `Attendance` + `DeviceAttendanceAck` persisted).
8. **Preserve conflicts for admin review**: `ALREADY_MARKED_TODAY`, `INVALID_STUDENT`, `INVALID_TIMESTAMP`, and `EVENT_ID_PAYLOAD_MISMATCH` keep historical `SYNCED` status on desktop and set `admin_review_required = 1` + `requires_admin_review = true`. **Never** silently mark uncertain attendance as confirmed.
9. **Complete window**: Desktop advances `last_checked_seq` atomically in `BEGIN IMMEDIATE` only after full response validation and sets `completed = 1` once `upper_bound_seq` is reached.

### Attendance State Distinction
- **Already present in restored DB**: Confirmed via `DUPLICATE_EVENT`.
- **Restored from device acknowledgement**: Confirmed via `CREATED` during `/reconcile`.
- **Requiring administrator review**: Flagged `admin_review_required = 1` (`ALREADY_MARKED_TODAY`, `INVALID_STUDENT`, `INVALID_TIMESTAMP`, `EVENT_ID_PAYLOAD_MISMATCH`).
- **Never synchronized**: Remains `PENDING` in `attendance_queue` and uploads via normal `POST /api/v1/device/attendance/batch`.

---

## 4. Desktop Offline Queue Protection Guarantees
- `attendance_queue` (`WAL` mode, `BEGIN IMMEDIATE`) persists `PENDING`, `SYNCED`, `TERMINAL_REJECTED`, `local_seq`, `client_event_id`, `synced_at_utc`, and `reconciliation_state` across restarts.
- Network/server failures record `last_error` without advancing `last_checked_seq`.
- Device revocation/suspension or safe disconnect (`SettingsPage`) never deletes `attendance_queue` records or OS Keychain encryption keys (`AES-256-GCM`).

---

## 5. Incident Playbooks

### A. Database Corruption
1. **Stop writes / put API in maintenance** to prevent split-brain writes.
2. **Preserve corrupted state** (snapshot/copy before touching).
3. **Restore** via managed PITR or `verify_restore.sh --target-db <new_db> --confirm-isolated-restore` into a clean instance; verify `alembic current`.
4. **Switch `DATABASE_URL`**, verify `/ready`, then publish a new recovery manifest for `recovery_point_utc`.

### B. Accidental Database Deletion
1. **Do not recreate with the same empty schema without restoring**.
2. Restore from PITR (to just before the `DROP` timestamp) or the latest verified `age`-encrypted `pg_dump` into a new instance.
3. Verify row counts and `alembic current`, cut over `DATABASE_URL`, and publish a recovery manifest if any post-backup transactions were lost.

### C. Cloud Database Failure
1. Fail over to managed read replica or restore latest PITR snapshot in the target region.
2. Update `DATABASE_URL` secret, verify `/ready` returns `200`, and publish a recovery manifest if RPO > 0.

### D. Compromised Recovery Credentials
1. **If `RECOVERY_MANIFEST_HMAC_KEY` is compromised**: Generate a new key (`RECOVERY_MANIFEST_KEY_ID=v2`), remove the compromised key from `RECOVERY_MANIFEST_VERIFY_KEYS`, and publish a new signed manifest immediately.
2. **If `age` private recovery key is compromised**: Generate a new `age` keypair, update `AGE_RECIPIENT`, run a fresh encrypted backup, and rotate/destroy old backups encrypted with the compromised key once verified.

### E. Lost Recovery Manifest
1. Check `python -m app.core.recovery --status` and check for `.pending` files.
2. If the manifest file was lost on disk but the anchor has a `COMMITTED` sequence `N`, publish a new manifest at sequence `N + 1` with the same `recovery_point_utc` (if still within the replay window) or verify no active recovery is needed.

### F. Lost or Stolen Device
1. Immediately **Revoke** the device in the Institute Dashboard (`/devices`) or `POST /api/v1/devices/{id}/revoke`.
2. `get_device_context` blocks all future `/device/*` calls immediately (even before JWT expiry).
3. Existing `Attendance` rows from that device remain intact; enroll a replacement kiosk.

### G. Device Offline for an Extended Period
- **Within 30 days (`DEVICE_MAX_OFFLINE_AGE`)**: Normal `PENDING` sync and `/reconcile` (if within `replay_window_until_utc`) succeed automatically once online.
- **Beyond 30 days**: Backend rejects events with `INVALID_TIMESTAMP` (`requires_admin_review = true`); desktop preserves `client_event_id` and marks `admin_review_required = 1` for manual attendance review.
- **Expired `replay_window_until_utc`**: `/reconcile` returns `409 Conflict`; desktop pauses cleanly (`completed = 0`) until an operator extends/publishes a new recovery manifest.

### H. Attendance Mismatch After Restoration
1. Inspect `DeviceSyncStatusPage` (`Events Admin Review` count) and desktop `attendance_queue` rows with `admin_review_required = 1`.
2. Inspect backend `AuditLog` (`DEVICE_ATTENDANCE_RECONCILED`) and `device_attendance_acks` for `EVENT_ID_PAYLOAD_MISMATCH` or `INVALID_STUDENT` (e.g., student deactivated after the original event) and resolve manually via the Institute Dashboard.
