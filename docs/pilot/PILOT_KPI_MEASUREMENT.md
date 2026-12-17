# Pilot KPI Measurement Plan

> **Note:** No pilot has been executed yet; no baseline or target numbers are fabricated below. All metrics will be measured from actual pilot logs, database records, and controlled ground-truth checks.

| KPI | How It Will Be Measured | Required Evidence |
|---|---|---|
| **Face Recognition Accuracy** | Compare kiosk recognition events against manual visual/roll-call ground truth on a sampled cohort during pilot days. | Ground-truth roll-call sheet vs. `attendance` records (`student_id`, `confidence_score`). |
| **False Acceptance Rate (FAR)** | Count of mismatched recognitions (wrong student marked or unknown person accepted) divided by total non-matching/impostor attempts in the sampled audit. | Incident log + manual verification sheet + `attendance` audit rows. |
| **False Rejection Rate (FRR)** | Count of enrolled students failing recognition within a bounded attempt window (e.g., 3–5s) divided by total enrolled student attempts in the sampled audit. | Kiosk observation log + affected `student_id` re-registration records. |
| **Average Recognition Latency** | Measure wall-clock elapsed time from frame capture start to `LocalRecognitionService` match result in kiosk telemetry/logs. | Timestamped kiosk timing logs (mean, p95). |
| **Attendance Throughput** | Students successfully marked per minute during peak morning entry window. | `attendance.created_at` / `check_in_time` per `device_id` histogram during entry window. |
| **Offline Queue Sync Success Rate** | `(Events reaching SYNCED without terminal error) / (Total enqueued events)` across all pilot kiosks. | Kiosk `attendance_queue` counts + `DEVICE_ATTENDANCE_BATCH_SYNCED` `AuditLog` `outcome_counts`. |
| **Sync Latency** | Time between `attendance_queue.created_at` (or connectivity restoration) and `attendance_queue.synced_at_utc` (`server_ack_at_utc`). | `attendance_queue` (`created_at`, `synced_at_utc`) + network outage log. |
| **Device Availability** | Percentage of scheduled school hours where each pilot kiosk is `Ready` (camera open, auth/cache fresh, no crash). | Kiosk uptime/status logs and operator incident log. |
| **API Availability** | `/health` and `/ready` 200 OK uptime percentage from external monitor + HTTP 5xx rate. | Health-check probe logs and Nginx/uvicorn access logs. |
| **Data Reconciliation Issues** | Count of `admin_review_required = 1` events, `EVENT_ID_PAYLOAD_MISMATCH`, or unexplained missing records. | `device_attendance_acks`, `AuditLog`, and `reconciliation_state` snapshots. |
