# Pilot Operations, Privacy & Incident Guide

## 1. Daily Kiosk Attendance Procedures
- **Daily Startup**: Launch **Face Attendance** → open **Device Sync & Status** → verify `Online (Server Authorized)` (or `Offline (Local Cache Ready)` within the 24-hour `OFFLINE_AUTH_MAX_AGE_SECONDS` / `EMBEDDING_CACHE_MAX_AGE_SECONDS` window) → open **Live Attendance**.
- **Student Recognition**: Student faces camera at ~0.5–1.5m under even lighting. Recognized student displays **name, roll number, class/section**, and check-in confirmation.
- **Duplicate Attendance Prevention**: Re-scanning the same student on the same institute-local date displays `ALREADY_MARKED_TODAY` without creating a second attendance record.
- **Unknown / Multiple / Poor-Quality Faces**:
  - Unknown faces (distance >= `0.50` threshold) are rejected without logging attendance.
  - `MULTIPLE_FACES` frames are rejected; only one student may stand in frame.
  - Poor lighting/blur causes `NO_FACE` or unknown rejection; adjust lighting or position.
- **Camera Permission / Hardware Failure**: If OS camera permission is denied or webcam is unplugged, `CameraService` displays an error banner in `AttendancePage` without crashing. Reconnect hardware or enable OS camera permission and restart capture.
- **Network Interruption & Offline Sync**:
  - Attendance continues offline using the AES-256-GCM encrypted SQLite cache and queues events in `attendance_queue` (`PENDING`, durable `client_event_id`).
  - Periodic background sync (`PERIODIC_SYNC_INTERVAL_MS = 5 min`) or manual **Upload Attendance** automatically uploads `PENDING` events to `POST /api/v1/device/attendance/batch` once connectivity returns.
- **End-of-Day Verification**:
  1. On each kiosk, check **Device Sync & Status** (`Pending Attendance: 0`) and **Attendance History** (confirm no unexpected `Local Pending` or `Local Rejected` rows).
  2. On the Web Institute Dashboard (`/dashboard` and `/attendance`), verify total marked present/absent counts and export CSV from Desktop `AttendanceHistoryPage` if needed.

---

## 2. Privacy & Data Handling
- **Communication & Consent**: Institute distributes parent/student privacy notice and collects required consent prior to face registration. *(Legal compliance must be reviewed by qualified counsel before launch; no compliance certification is claimed here.)*
- **Biometric Access Restrictions**: Raw embeddings are never exposed on human Web Dashboard endpoints; desktop caches are AES-256-GCM encrypted with keys stored only in OS Keychain / Credential Manager.
- **Retention, Deactivation & Deletion**:
  - Deactivating a student (`DELETE /api/v1/students/{id}` or Web/Desktop **Deactivate**) sets `status="INACTIVE"`, deactivates their embeddings, and emits a `DELETE` tombstone so kiosks remove their local embedding on next sync.
  - Formal data-deletion requests require an authorized database/retention procedure by the operator.
- **Administrator Responsibilities**: Protect admin credentials, revoke lost devices immediately (`/devices`), and never share one-time device secrets.

---

## 3. Pilot Support & Incident Management
- **Support Escalation**: Institute Admin → Pilot Technical Lead (Tier 1) → Backend/Infra On-Call (Tier 2).
- **Reporting**: Institute Admin reports issues with timestamp, kiosk identifier, screenshot/error text, and affected student roll number (never send raw biometric data or secrets).
- **Device Failure**: Deploy spare enrolled kiosk or switch to manual web attendance (`POST /api/v1/attendance/mark`), then **Revoke** failed/lost hardware on `/devices`.
- **Attendance Mismatches**: Inspect `DeviceSyncStatusPage` (`Events Admin Review`), desktop `attendance_queue` (`admin_review_required = 1`), and backend `AuditLog` (`DEVICE_ATTENDANCE_RECONCILED`).
- **Backup & Recovery Escalation**: Follow `database/DISASTER_RECOVERY_RUNBOOK.md` (never restore over production in place; publish recovery manifest after PITR).
- **Software Updates**: Distribute only signed/notarized installers (`desktop-app/DISTRIBUTION.md`). Upgrades preserve `face_attendance_local.db` and OS Keychain/Credential Manager entries.
