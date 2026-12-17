import os
import warnings
from pathlib import Path

from dotenv import load_dotenv

_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(_ENV_PATH if _ENV_PATH.exists() else None)

ENROLLMENT_IMAGES_DIR = Path(
    os.getenv(
        "ENROLLMENT_IMAGES_DIR",
        str(Path(__file__).resolve().parents[2] / "enrollment_images"),
    )
)

DATABASE_URL = os.getenv("DATABASE_URL")

SECRET_KEY = os.getenv("SECRET_KEY")

ALGORITHM = os.getenv("ALGORITHM")

_expire_raw = os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES")

if not SECRET_KEY or not SECRET_KEY.strip():
    raise RuntimeError("SECRET_KEY must be configured in environment or backend/.env.")

if len(SECRET_KEY) < 32:
    warnings.warn(
        "SECRET_KEY is shorter than 32 characters; configure a stronger key for production.",
        UserWarning,
        stacklevel=2,
    )

if not ALGORITHM or not ALGORITHM.strip():
    raise RuntimeError("ALGORITHM must be configured in environment or backend/.env.")

if not _expire_raw:
    raise RuntimeError(
        "ACCESS_TOKEN_EXPIRE_MINUTES must be configured in environment or backend/.env."
    )

ACCESS_TOKEN_EXPIRE_MINUTES = int(_expire_raw)
if ACCESS_TOKEN_EXPIRE_MINUTES <= 0:
    raise RuntimeError("ACCESS_TOKEN_EXPIRE_MINUTES must be a positive integer.")

SELECTION_TOKEN_EXPIRE_MINUTES = int(os.getenv("SELECTION_TOKEN_EXPIRE_MINUTES", "5"))

DEVICE_TOKEN_EXPIRE_MINUTES = int(os.getenv("DEVICE_TOKEN_EXPIRE_MINUTES", "15"))
if DEVICE_TOKEN_EXPIRE_MINUTES <= 0:
    raise RuntimeError("DEVICE_TOKEN_EXPIRE_MINUTES must be a positive integer.")

DEVICE_TOKEN_AUDIENCE = os.getenv(
    "DEVICE_TOKEN_AUDIENCE", "face-attendance-device"
).strip()
if not DEVICE_TOKEN_AUDIENCE:
    raise RuntimeError("DEVICE_TOKEN_AUDIENCE must not be empty.")

JWT_ISSUER = os.getenv("JWT_ISSUER", "face-attendance-api").strip()
if not JWT_ISSUER:
    raise RuntimeError("JWT_ISSUER must not be empty.")

# Environment & Email Delivery Configuration
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").strip().lower()

_WEAK_SECRET_PLACEHOLDERS = frozenset(
    {"changeme", "secret", "dev-secret", "development", "password", "replace-me"}
)
if ENVIRONMENT == "production":
    if (
        len(SECRET_KEY.strip()) < 32
        or SECRET_KEY.strip().lower() in _WEAK_SECRET_PLACEHOLDERS
    ):
        raise RuntimeError(
            "Production startup blocked: SECRET_KEY must be at least 32 characters and not a placeholder."
        )
    if ALGORITHM not in ("HS256", "HS384", "HS512"):
        raise RuntimeError(
            "Production startup blocked: ALGORITHM must be HS256, HS384, or HS512."
        )

AUTH_COOKIE_NAME = os.getenv("AUTH_COOKIE_NAME", "fa_access_token").strip() or "fa_access_token"
CSRF_COOKIE_NAME = os.getenv("CSRF_COOKIE_NAME", "fa_csrf_token").strip() or "fa_csrf_token"
COOKIE_SECURE = os.getenv(
    "COOKIE_SECURE", "true" if ENVIRONMENT == "production" else "false"
).strip().lower() in ("1", "true", "yes")
COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "lax").strip().lower()
if COOKIE_SAMESITE not in ("lax", "strict", "none"):
    raise RuntimeError("COOKIE_SAMESITE must be 'lax', 'strict', or 'none'.")
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "disabled").strip().lower()
FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "http://localhost:3000").rstrip("/")

EMAIL_VERIFICATION_EXPIRE_HOURS = int(
    os.getenv("EMAIL_VERIFICATION_EXPIRE_HOURS", "24")
)
RESEND_VERIFICATION_COOLDOWN_SECONDS = int(
    os.getenv("RESEND_VERIFICATION_COOLDOWN_SECONDS", "60")
)
INVITATION_EXPIRE_HOURS = int(os.getenv("INVITATION_EXPIRE_HOURS", "72"))

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL")
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)

# Rate Limiting & Trusted Proxy Configuration
REDIS_URL = os.getenv("REDIS_URL", "").strip() or None
REDIS_CONNECT_TIMEOUT_SECONDS = float(
    os.getenv("REDIS_CONNECT_TIMEOUT_SECONDS", "1.0")
)
if REDIS_CONNECT_TIMEOUT_SECONDS <= 0:
    raise RuntimeError("REDIS_CONNECT_TIMEOUT_SECONDS must be positive.")

RATE_LIMIT_FAILURE_POLICY = (
    os.getenv("RATE_LIMIT_FAILURE_POLICY", "fail_open").strip().lower()
)
if RATE_LIMIT_FAILURE_POLICY not in ("fail_open", "fail_closed"):
    raise RuntimeError(
        "RATE_LIMIT_FAILURE_POLICY must be 'fail_open' or 'fail_closed'."
    )

RATE_LIMIT_MAX_KEYS = int(os.getenv("RATE_LIMIT_MAX_KEYS", "10000"))
if RATE_LIMIT_MAX_KEYS <= 0:
    raise RuntimeError("RATE_LIMIT_MAX_KEYS must be a positive integer.")

WEB_CONCURRENCY = int(os.getenv("WEB_CONCURRENCY", "1"))
REQUIRE_SHARED_RATE_LIMIT = os.getenv(
    "REQUIRE_SHARED_RATE_LIMIT", "false"
).strip().lower() in ("1", "true", "yes")
TRUSTED_PROXY_CIDRS = tuple(
    part.strip()
    for part in os.getenv("TRUSTED_PROXY_CIDRS", "").split(",")
    if part.strip()
)
TRUSTED_PROXY_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "0"))
if TRUSTED_PROXY_HOPS < 0:
    raise RuntimeError("TRUSTED_PROXY_HOPS must be a non-negative integer.")

# Human Authentication Rate Limiting
LOGIN_RATE_LIMIT = int(os.getenv("LOGIN_RATE_LIMIT", "10"))
if LOGIN_RATE_LIMIT <= 0:
    raise RuntimeError("LOGIN_RATE_LIMIT must be a positive integer.")

LOGIN_RATE_WINDOW_SECONDS = float(os.getenv("LOGIN_RATE_WINDOW_SECONDS", "60"))
if LOGIN_RATE_WINDOW_SECONDS <= 0:
    raise RuntimeError("LOGIN_RATE_WINDOW_SECONDS must be positive.")

REGISTER_RATE_LIMIT = int(os.getenv("REGISTER_RATE_LIMIT", "5"))
if REGISTER_RATE_LIMIT <= 0:
    raise RuntimeError("REGISTER_RATE_LIMIT must be a positive integer.")

REGISTER_RATE_WINDOW_SECONDS = float(
    os.getenv("REGISTER_RATE_WINDOW_SECONDS", "300")
)
if REGISTER_RATE_WINDOW_SECONDS <= 0:
    raise RuntimeError("REGISTER_RATE_WINDOW_SECONDS must be positive.")

# CORS & HTTP Security Headers
_raw_cors_origins = os.getenv("CORS_ALLOWED_ORIGINS")
if _raw_cors_origins is not None:
    CORS_ALLOWED_ORIGINS = tuple(
        origin.strip().rstrip("/")
        for origin in _raw_cors_origins.split(",")
        if origin.strip()
    )
elif ENVIRONMENT == "production":
    CORS_ALLOWED_ORIGINS = ()
else:
    CORS_ALLOWED_ORIGINS = (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    )

if "*" in CORS_ALLOWED_ORIGINS:
    raise RuntimeError(
        "Wildcard '*' is not allowed in CORS_ALLOWED_ORIGINS when credentials are enabled."
    )

ENABLE_HSTS = os.getenv("ENABLE_HSTS", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
HSTS_MAX_AGE_SECONDS = int(os.getenv("HSTS_MAX_AGE_SECONDS", "31536000"))
if HSTS_MAX_AGE_SECONDS < 0:
    raise RuntimeError("HSTS_MAX_AGE_SECONDS must be non-negative.")

# Database Connection Pool Resilience
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
if DB_POOL_SIZE <= 0:
    raise RuntimeError("DB_POOL_SIZE must be a positive integer.")

DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "10"))
if DB_MAX_OVERFLOW < 0:
    raise RuntimeError("DB_MAX_OVERFLOW must be non-negative.")

DB_POOL_RECYCLE_SECONDS = int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800"))
if DB_POOL_RECYCLE_SECONDS < 0:
    raise RuntimeError("DB_POOL_RECYCLE_SECONDS must be non-negative.")

DB_POOL_TIMEOUT_SECONDS = int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "30"))
if DB_POOL_TIMEOUT_SECONDS <= 0:
    raise RuntimeError("DB_POOL_TIMEOUT_SECONDS must be a positive integer.")

# External Recovery Manifest (authoritative outside PostgreSQL)
RECOVERY_MANIFEST_PATH = os.getenv("RECOVERY_MANIFEST_PATH", "").strip() or None
RECOVERY_MANIFEST_HMAC_KEY = (
    os.getenv("RECOVERY_MANIFEST_HMAC_KEY", "").strip() or None
)
RECOVERY_MANIFEST_KEY_ID = (
    os.getenv("RECOVERY_MANIFEST_KEY_ID", "v1").strip() or "v1"
)
RECOVERY_MANIFEST_VERIFY_KEYS_RAW = os.getenv(
    "RECOVERY_MANIFEST_VERIFY_KEYS", ""
).strip()
RECOVERY_ANCHOR_PATH = os.getenv("RECOVERY_ANCHOR_PATH", "").strip() or None
