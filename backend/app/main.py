import logging

import app.models  # noqa: F401  # Ensure all SQLAlchemy models are registered on Base.metadata
from app.api.attendance import router as attendance_router
from app.api.auth import router as auth_router
from app.api.classes import router as classes_router
from app.api.dashboard import router as dashboard_router
from app.api.device_auth import router as device_auth_router
from app.api.device_sync import router as device_sync_router
from app.api.devices import router as devices_router
from app.api.face_registration import router as face_router
from app.api.institute import router as institute_router
from app.api.me import router as me_router
from app.api.memberships import router as memberships_router
from app.api.platform import router as platform_router
from app.api.sections import router as sections_router
from app.api.students import router as students_router
from app.core.config import (
    CORS_ALLOWED_ORIGINS,
    ENABLE_HSTS,
    ENVIRONMENT,
    HSTS_MAX_AGE_SECONDS,
    REDIS_CONNECT_TIMEOUT_SECONDS,
    REDIS_URL,
    REQUIRE_SHARED_RATE_LIMIT,
    WEB_CONCURRENCY,
)
from app.core.recovery import RecoveryStatus, evaluate_recovery_state
from app.database.session import get_db
from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

app = FastAPI(title="Face Attendance System", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(CORS_ALLOWED_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
)


# Note: Production deployments must terminate TLS at the reverse proxy/load balancer
# and enforce HTTPS redirects and HSTS at the edge as well.
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if request.url.path.startswith("/api/v1/auth") or request.url.path.startswith(
        "/api/v1/device/auth"
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    if ENABLE_HSTS and ENVIRONMENT == "production":
        response.headers.setdefault(
            "Strict-Transport-Security",
            f"max-age={HSTS_MAX_AGE_SECONDS}; includeSubDomains",
        )
    return response


app.include_router(auth_router, prefix="/api/v1/auth", tags=["Authentication"])
app.include_router(me_router, prefix="/api/v1", tags=["Admin"])
app.include_router(platform_router, prefix="/api/v1/platform", tags=["Platform Admin"])
app.include_router(
    memberships_router, prefix="/api/v1/memberships", tags=["Memberships"]
)
app.include_router(classes_router, prefix="/api/v1", tags=["Classes"])
app.include_router(sections_router, prefix="/api/v1", tags=["Sections"])
app.include_router(students_router, prefix="/api/v1", tags=["Students"])
app.include_router(face_router, prefix="/api/v1", tags=["Face Registration"])
app.include_router(attendance_router, prefix="/api/v1", tags=["Attendance"])
app.include_router(devices_router, prefix="/api/v1", tags=["Devices"])
app.include_router(device_auth_router, prefix="/api/v1", tags=["Device Auth"])
app.include_router(device_sync_router, prefix="/api/v1", tags=["Device Sync"])
app.include_router(dashboard_router, prefix="/api/v1", tags=["Dashboard"])
app.include_router(institute_router, prefix="/api/v1", tags=["Institute"])


@app.get("/")
def root():
    return {"status": "running", "message": "Face Attendance API"}


@app.get("/health")
def health():
    """Lightweight liveness probe (no external dependencies or secret exposure)."""
    return {"status": "ok"}


def _check_redis_ready() -> bool:
    import redis

    client = redis.Redis.from_url(
        REDIS_URL,
        socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
    )
    return bool(client.ping())


@app.get("/ready")
def ready(db: Session = Depends(get_db)):
    """Readiness probe verifying PostgreSQL (and Redis when configured/required)."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Readiness database check failed (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unavailable", "database": "unavailable"},
        )

    redis_required = bool(REDIS_URL) or (
        ENVIRONMENT == "production"
        and (WEB_CONCURRENCY > 1 or REQUIRE_SHARED_RATE_LIMIT)
    )
    rec_state = evaluate_recovery_state()
    if rec_state.status in (RecoveryStatus.INVALID, RecoveryStatus.UNAVAILABLE):
        logger.warning(
            "Readiness recovery manifest check reported %s", rec_state.status.value
        )

    if redis_required:
        if not REDIS_URL:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "unavailable",
                    "database": "ok",
                    "redis": "unavailable",
                    "recovery_manifest": rec_state.status.value,
                    "rollback_protection": rec_state.rollback_protection,
                },
            )
        try:
            if not _check_redis_ready():
                raise RuntimeError("Redis ping failed")
        except Exception as exc:
            logger.warning("Readiness Redis check failed (%s)", type(exc).__name__)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "unavailable",
                    "database": "ok",
                    "redis": "unavailable",
                    "recovery_manifest": rec_state.status.value,
                    "rollback_protection": rec_state.rollback_protection,
                },
            )
        return {
            "status": "ready",
            "database": "ok",
            "redis": "ok",
            "recovery_manifest": rec_state.status.value,
            "rollback_protection": rec_state.rollback_protection,
            "recovery_pending_diagnostic": rec_state.pending_diagnostic,
        }

    return {
        "status": "ready",
        "database": "ok",
        "redis": "not_required",
        "recovery_manifest": rec_state.status.value,
        "rollback_protection": rec_state.rollback_protection,
        "recovery_pending_diagnostic": rec_state.pending_diagnostic,
    }
