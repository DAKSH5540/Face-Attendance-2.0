# Pilot Readiness Checklist (1 Institute, ~3,000–5,000 Students)

> **Status:** Pre-pilot preparation. No real pilot has been conducted and no production cloud resources have been provisioned.

| Area | Implemented / Verified in Repo | Pending Configuration / Unverified Before Pilot |
|---|---|---|
| **Backend Deployment** | FastAPI app, `Dockerfile`, `docker-compose.prod.yml`, `nginx.prod.conf`, `/health`, `/ready`, production secret startup checks. | Provision production host/containers, TLS certs, `ENVIRONMENT=production`, `SECRET_KEY`, and run live `/ready` check. |
| **Database & Migrations** | PostgreSQL schema + migrations up to `d7e2f4a9c1b0` tested on SQLite; `face_attendance` untouched at `914ed3f16921`. | Provision managed PostgreSQL (`sslmode=require`, PITR), take backup, and apply `alembic upgrade head` (`b0a67151f7bb`, `c4d9e8a1b2f3`, `d7e2f4a9c1b0`). |
| **Redis Rate Limiting** | Shared `SlidingWindowRateLimiter` with `fail_closed` policy and Redis TLS support. | Provision managed Redis (`rediss://`, auth), set `REQUIRE_SHARED_RATE_LIMIT=true` and `RATE_LIMIT_FAILURE_POLICY=fail_closed`. |
| **Web Dashboards** | Next.js Institute Dashboard (`/dashboard`, `/students`, `/classes`, `/attendance`, `/devices`) and Platform Super Admin Dashboard (`/platform*`) built with `tsc` + `next build --webpack` passing. | Deploy behind HTTPS reverse proxy on same origin so `HttpOnly` `SameSite=Lax` cookies and CSRF headers operate live. |
| **Desktop Installers** | PyInstaller `.spec`, macOS DMG script, Windows Inno Setup `.iss`, and GitHub Actions workflows created. | Run CI builds on `macos-14` and `windows-latest`, add brand icons, **code-sign & notarize** (Apple Developer ID + Windows Authenticode). Do **not** distribute unsigned installers. |
| **Device Enrollment** | One-time enrollment codes, admin approval, secret provisioning, revocation, and secret rotation verified in tests. | Enroll and approve physical pilot kiosk hardware on site. |
| **Camera Compatibility** | `CameraService` + `FaceRegistrationCaptureWorker` + `AttendancePage` verified on local macOS webcam and unit tests. | Verify target pilot kiosk webcams under real lighting and distance conditions. |
| **Backup & Recovery** | `backup_postgres.sh`, `verify_restore.sh`, `recovery.py` anchor-first manifest, and `DISASTER_RECOVERY_RUNBOOK.md` ready. | Install `age`, configure off-site backup storage + failure alerts, configure production CAS `RecoverySequenceAnchor`, and run an isolated restore drill. |
| **Auth & Authorization** | Separate human (`HttpOnly` cookie + CSRF), platform (`PLATFORM_SUPER_ADMIN`), and device (Bearer JWT) auth verified. | Configure production `CORS_ALLOWED_ORIGINS`, `COOKIE_SECURE=true`, `ENABLE_HSTS=true`, and SMTP email verification if required. |
| **Student Data Privacy** | Local AES-256-GCM SQLite cache + OS Keychain/Credential Manager; no raw embeddings on human dashboard APIs; no secrets in logs. | Obtain institute/parent consent notices and complete legal/privacy review for biometric processing. |
| **Operational Support** | Runbook, KPI plan, and exit criteria documented. | Assign named on-call owner, institute admin contact, and support channel before Day 1. |
