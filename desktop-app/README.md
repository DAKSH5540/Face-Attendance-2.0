# Desktop Client Application

This is the desktop application for the Face Attendance System. It accesses local camera feeds to capture faces, match them using backend APIs, and log attendance in real-time.

## Technologies
- **UI Framework:** PyQt6 / PySide6
- **Computer Vision:** OpenCV (opencv-python)
- **API Client:** requests


## Local SQLite Attendance Queue & PITR Reconciliation Preparation

### `local_seq` and Stable Pagination
- `attendance_queue` uses `local_seq INTEGER PRIMARY KEY AUTOINCREMENT` with `client_event_id TEXT NOT NULL UNIQUE`.
- Existing databases using `client_event_id` as the primary key are transactionally migrated inside `BEGIN IMMEDIATE` (`LocalDatabase.initialize()`), preserving every existing row, `client_event_id`, `created_at`, `device_event_time_utc`, payload fields, and `PENDING` / `SYNCED` / `TERMINAL_REJECTED` statuses.
- `local_seq` provides a monotonically increasing integer cursor (`ix_attendance_queue_sync_status_seq` on `(sync_status, local_seq)`) for stable, deterministic pagination during future PITR reconciliation without skipping or duplicating rows.

### `synced_at_utc` and `sync_outcome` Semantics
- `synced_at_utc TEXT NULL`: Stores the authoritative post-commit server acknowledgement timestamp (`server_ack_at_utc` from `POST /api/v1/device/attendance/batch`) normalized to UTC ISO-8601. Device local time is **never** substituted when `server_ack_at_utc` is absent or invalid, and an existing valid `synced_at_utc` is never overwritten during ordinary repeated synchronization. Remains `NULL` for `PENDING` and `TERMINAL_REJECTED` rows.
- `sync_outcome TEXT NULL`: Preserves the explicit backend per-event outcome (`CREATED`, `DUPLICATE_EVENT`, `ALREADY_SYNCED`, `ALREADY_MARKED_TODAY`, `INVALID_STUDENT`, `INVALID_TIMESTAMP`, `EVENT_ID_PAYLOAD_MISMATCH`).
- **Legacy `SYNCED` rows**: Rows synchronized before `server_ack_at_utc` existed (or against older backend responses) retain `synced_at_utc = NULL` so future reconciliation can identify them explicitly without fabricated timestamps.

### `reconciliation_state` Checkpoint Persistence
- Singleton table `reconciliation_state` (`id INTEGER PRIMARY KEY CHECK (id = 1)`) persists `active_recovery_generation`, `recovery_point_utc`, `replay_window_until_utc`, `last_checked_seq`, `upper_bound_seq`, `completed`, and `updated_at_utc` across application restarts and generation changes without deleting queue history.

### Phase Scope
- **Preparation only**: This phase prepares the local SQLite schema, acknowledgement persistence, and checkpoint storage; it does **not** start or execute PITR reconciliation or replay.
