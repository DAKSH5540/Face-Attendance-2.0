# Production Deployment & Operations Guide

> **Readiness Disclaimer:** This repository contains container definitions, reverse-proxy configuration, and CI/CD templates, **not** a deployed production environment. The system is **not yet production-ready** until the unverified runtime items and cloud prerequisites listed in Section 11 are completed and validated in a Docker-enabled staging environment.

---

## 1. Architecture & Sizing Estimates

### Services & Containers
- **Reverse Proxy (`nginx:1.27-alpine`)**: Terminates TLS (`443`), serves Let's Encrypt ACME HTTP-01 challenges (`/.well-known/acme-challenge/`) and redirects all other HTTP (`80`) to HTTPS, enforces edge rate limits and security headers (`Content-Security-Policy-Report-Only`), and routes `/` to Next.js and `/api/v1/`, `/health`, `/ready` to FastAPI on the same origin.
- **FastAPI Backend (`backend/Dockerfile`)**: Stateless Python 3.11-slim container running as non-root `appuser` (UID `1001`) with `Pillow` for photo validation and pure exec-form `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers` (reading `WEB_CONCURRENCY` and `FORWARDED_ALLOW_IPS` directly from the environment).
- **Next.js Web App (`web/Dockerfile`)**: Node 22-alpine standalone Next.js 16 container running as non-root `nextjs` (UID `1001`) with `NEXT_PUBLIC_API_BASE_URL=/api/v1`.
- **External Managed PostgreSQL**: Managed PostgreSQL 16+ (or 18) with `sslmode=require`, automated daily snapshots, and PITR WAL archiving.
- **External Managed Redis**: Managed Redis 7+ with TLS (`rediss://`) and password authentication for shared multi-worker rate limiting.
- **Desktop Kiosks**: PySide6 desktop app installed on on-site macOS/Windows attendance machines (not containerized).

### Network & Persistent Volumes (`deployment/docker-compose.prod.yml`)
- **Dedicated Network (`app_net`)**: Bridge network with IPAM subnet `172.28.0.0/24`. `nginx` is pinned to static IP `172.28.0.10`.
- **Persistent Named Volumes**:
  - `recovery_state` → `/var/lib/face-attendance/recovery` (external PITR recovery manifest & sequence anchor; must remain outside `PGDATA`).
  - `enrollment_images` → `/var/lib/face-attendance/enrollment_images` (student representative enrollment JPEGs; never exposed directly via Nginx static routes).

### Estimated Pilot Sizing (1 Institute, ~3,000–5,000 Students)
> **Note:** Planning estimates only, not measured production benchmarks.
- **App Host (Nginx + Web + Backend)**: 2 vCPU, 4 GB RAM, 30–40 GB SSD (`WEB_CONCURRENCY=2`).
- **Managed PostgreSQL**: 2 vCPU, 4 GB RAM, 50 GB SSD (daily backups + PITR WAL retention).
- **Managed Redis**: 1 vCPU, 512 MB RAM (short-window rate-limit counters).

---

## 2. Domain, TLS, ACME & Proxy Trust
- Use a **single origin** (e.g., `attendance.yourdomain.in`) for both Next.js (`/`) and FastAPI (`/api/v1/`) so `HttpOnly`, `Secure`, `SameSite=Lax` session cookies (`fa_access_token`) and double-submit CSRF cookies (`fa_csrf_token`) work without cross-site issues.
- Replace `REPLACE_WITH_PRODUCTION_DOMAIN` in `deployment/nginx.prod.conf` with your actual domain before starting Nginx.
- **Let's Encrypt / ACME TLS Provisioning & Renewal**:
  1. Port 80 serves `/.well-known/acme-challenge/` from `/var/www/certbot` (mounted from `./certbot/www`).
  2. Issue certificates with `certbot certonly --webroot -w ./deployment/certbot/www -d <your-domain>` and place/symlink `fullchain.pem` and `privkey.pem` under `./deployment/certs/`.
  3. Automate renewal with: `certbot renew --quiet --deploy-hook "docker compose -f deployment/docker-compose.prod.yml exec -T nginx nginx -s reload"`.
- **Proxy Trust**: `nginx` connects to `backend:8000` from `172.28.0.10`. Keep `TRUSTED_PROXY_CIDRS=172.28.0.10/32` and `FORWARDED_ALLOW_IPS=172.28.0.10` synchronized (never use `*`).

---

## 3. Production Environment Configuration
Copy `deployment/.env.production.example` to `deployment/.env.production` outside git (`chmod 600`). Never commit real secrets.

Generate strong random keys with:
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Mandatory variables (enforced by `backend/app/core/config.py` startup checks):
- **Runtime:** `ENVIRONMENT=production`, `WEB_CONCURRENCY=2`
- **JWT & Signing:** `SECRET_KEY` (≥ 32 chars, non-placeholder), `ALGORITHM=HS256`
- **PostgreSQL:** `DATABASE_URL` (`postgresql+psycopg2://...?sslmode=require`), `DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=20`, `DB_POOL_RECYCLE_SECONDS=1800`, `DB_POOL_TIMEOUT_SECONDS=30`
- **Redis:** `REDIS_URL` (`rediss://...`), `REQUIRE_SHARED_RATE_LIMIT=true`, `RATE_LIMIT_FAILURE_POLICY=fail_closed`
- **Proxy, CORS & Cookies:** `FRONTEND_BASE_URL`, `CORS_ALLOWED_ORIGINS` (explicit origin, never `*`), `TRUSTED_PROXY_CIDRS=172.28.0.10/32`, `FORWARDED_ALLOW_IPS=172.28.0.10`, `COOKIE_SECURE=true`, `COOKIE_SAMESITE=lax`, `ENABLE_HSTS=true`
- **Storage & Recovery:** `ENROLLMENT_IMAGES_DIR=/var/lib/face-attendance/enrollment_images`, `RECOVERY_MANIFEST_PATH`, `RECOVERY_ANCHOR_PATH`, `RECOVERY_MANIFEST_HMAC_KEY`

---

## 4. PostgreSQL Migration Chain & Procedure
- **Current Alembic `head`:** `d7e2f4a9c1b0` (`add_device_attendance_acks`).
- **Complete linear migration chain (`backend/migrations/versions/`):**
  1. `2f9346e3a6fe` (`baseline_existing_schema`)
  2. `f06406243608` (`add_saas_foundation_tables`)
  3. `80dc20fad67c` (`migrate_existing_data_to_first_institute`)
  4. `ed1dd71a923d` (`add_email_verification_and_invitations`)
  5. `914ed3f16921` (`enforce_multi_tenant_constraints`)
  6. `b0a67151f7bb` (`add_device_management_tables`)
  7. `c4d9e8a1b2f3` (`add_student_metadata_sync`)
  8. `d7e2f4a9c1b0` (`add_device_attendance_acks`) — **current `head`**

### Backup-First Migration Procedure (Manual)
Migrations are **never** run automatically by CI or container startup. Before running `alembic upgrade head` against a target database:
1. Take and verify an encrypted PostgreSQL backup (`database/scripts/backup_postgres.sh` and `database/scripts/verify_restore.sh --verify-only`).
2. Run Alembic upgrade explicitly:
   ```bash
   docker compose -f deployment/docker-compose.prod.yml exec backend alembic upgrade head
   ```
3. Confirm `alembic current` reports `d7e2f4a9c1b0 (head)`.

---

## 5. Container Build & Startup
```bash
docker compose -f deployment/docker-compose.prod.yml build
docker compose -f deployment/docker-compose.prod.yml up -d
```

---

## 6. Post-Deployment Verification & Health Checks
1. **Liveness:** `curl -fsS https://<your-domain>/health` → `{"status":"ok"}`.
2. **Readiness:** `curl -fsS https://<your-domain>/ready` → HTTP `200` with `"database":"ok"`, `"redis":"ok"`.
3. **Web & Auth:** Open `https://<your-domain>/login`, sign in, and verify `GET /api/v1/me` succeeds with `HttpOnly` + CSRF cookies.
4. **Photo Storage:** Verify representative photo retrieval (`GET /api/v1/students/{id}/face-photo`) and confirm files persist across `docker compose restart backend`.

---

## 7. Monitoring & Rollback
- **Health & Dependencies:** Poll `/health` and `/ready` every 30s.
  - Alert and stop routing traffic on any **non-200 `/ready` response** (PostgreSQL or required Redis unavailable).
  - Also alert if `/ready` returns HTTP `200` with `recovery_manifest` equal to `"invalid"` or `"unavailable"` (normal attendance/login stays online, while PITR reconciliation is safely withheld until resolved).
- **Logs & Privacy:** Ship container stdout/stderr to centralized logging. Never log passwords, JWTs, device secrets, or biometric embeddings.
- **Rollback:**
  1. Re-deploy the previous immutable SHA-tagged container images (`docker compose -f deployment/docker-compose.prod.yml up -d`).
  2. For data-loss incidents, restore PostgreSQL via PITR into an isolated cluster, switch traffic, and publish a new recovery manifest (`python -m app.core.recovery`) so desktop kiosks reconcile lost attendance events safely.

---

## 8. Implementation & Verification Status

### Implemented and Tested
- FastAPI backend auth, tenant isolation, rate limiting (Redis Lua + in-memory fallback), recovery manifest/anchor, attendance reconciliation, and face-photo upload/retrieval (`unittest` suites).
- Next.js TypeScript typecheck (`tsc --noEmit`) and production build (`next build --webpack`).
- Alembic linear migration chain verified up to `d7e2f4a9c1b0 (head)`.
- PostgreSQL encrypted backup and restore-verification scripts (`database/scripts/`).

### Implemented but Not Runtime-Tested (Docker/Nginx Unavailable in Audit Environment)
- `backend/Dockerfile` and `web/Dockerfile` full container builds.
- `deployment/docker-compose.prod.yml` multi-container startup, `app_net` (`172.28.0.0/24`) IPAM assignment (`172.28.0.10`), and persistent volume mounts (`recovery_state`, `enrollment_images`).
- `deployment/nginx.prod.conf` `nginx -t` syntax, TLS termination, ACME webroot challenge, `Content-Security-Policy-Report-Only`, and edge `limit_req_zone` behavior.
- GHCR image publishing workflow in `.github/workflows/ci-cd.yml`.

### Not Yet Implemented
- Cloud host, managed PostgreSQL, and managed Redis provisioning.
- Production domain DNS, Let's Encrypt TLS certificate issuance, and centralized log/alerting integration.
- Automated CD deployment step (intentionally manual at this stage).
