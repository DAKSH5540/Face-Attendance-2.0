# Pilot Exit Criteria (Go / No-Go Gate for SaaS Launch)

Progressing from the single-institute pilot (3,000–5,000 students) to broader SaaS launch requires **all** of the following criteria to be verified with documented evidence:

1. **Zero Open Critical/High Security Issues**:
   - Production `HttpOnly`/`Secure`/`SameSite=Lax` cookie auth, CSRF protection, Redis `fail_closed` multi-worker rate limiting, and TLS/HSTS verified in live staging/pilot.
   - All distributed desktop installers are code-signed (and Apple-notarized on macOS).
2. **Zero Unexplained Attendance Loss**:
   - Every offline and online attendance event recorded during the pilot is accounted for in PostgreSQL (`attendance` / `device_attendance_acks`) or explicitly explained in `admin_review_required` logs.
3. **Stable Multi-Day Device Operation**:
   - Kiosks operate across consecutive school days without UI freezes, QThread crashes, camera lockups, or memory leaks.
4. **Acceptable Measured Recognition Performance**:
   - Measured accuracy, FAR, FRR, latency, and peak-hour throughput meet the institute's operational acceptance threshold based on actual `PILOT_KPI_MEASUREMENT.md` evidence.
5. **Reliable Offline/Online Synchronization & Reconciliation**:
   - Simulated or real network outages recover automatically via `AttendanceSyncService` without duplicate attendance or lost records.
6. **Verified Backup & Recovery Drill**:
   - Encrypted `pg_dump` + `age` backup and isolated `verify_restore.sh` restore drill completed cleanly on production-like infrastructure, with PITR verified.
7. **Positive Institute Administrator Sign-Off**:
   - Written feedback from the pilot institute's administrators confirming usability of the Web Dashboard, Desktop Kiosk, and daily verification workflow.
8. **Legal & Privacy Review Completed**:
   - Biometric consent notices, retention schedules, and deletion procedures reviewed for the target jurisdiction prior to multi-institute onboarding.
