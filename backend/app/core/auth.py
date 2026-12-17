from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

from app.core.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    DEVICE_TOKEN_AUDIENCE,
    DEVICE_TOKEN_EXPIRE_MINUTES,
    JWT_ISSUER,
    SECRET_KEY,
)
from jose import jwt

TOKEN_SCOPE_PLATFORM = "platform"
TOKEN_SCOPE_TENANT = "tenant"
TOKEN_SCOPE_SELECT = "select"
TOKEN_SCOPE_DEVICE = "device"
DEVICE_TOKEN_TYPE = "device_access"
VALID_TOKEN_SCOPES = {TOKEN_SCOPE_PLATFORM, TOKEN_SCOPE_TENANT, TOKEN_SCOPE_SELECT}


def create_access_token(
    subject: str,
    token_version: int,
    scope: str,
    institute_id: Optional[int] = None,
    expires_minutes: Optional[int] = None,
) -> str:
    """Create a signed, timezone-aware UTC JWT for platform, tenant, or select scope."""
    if scope not in VALID_TOKEN_SCOPES:
        raise ValueError(f"Invalid token scope: {scope}")
    if scope == TOKEN_SCOPE_TENANT and institute_id is None:
        raise ValueError("Tenant-scoped tokens require institute_id")
    if scope != TOKEN_SCOPE_TENANT and institute_id is not None:
        raise ValueError("Only tenant-scoped tokens may carry inst_id")

    now = datetime.now(timezone.utc)
    ttl_minutes = (
        expires_minutes if expires_minutes is not None else ACCESS_TOKEN_EXPIRE_MINUTES
    )
    expire = now + timedelta(minutes=ttl_minutes)

    to_encode = {
        "sub": str(subject),
        "tv": int(token_version),
        "scope": scope,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
        "jti": uuid4().hex,
    }
    if institute_id is not None:
        to_encode["inst_id"] = int(institute_id)

    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and validate required human JWT claims and types."""
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])

    if (
        payload.get("scope") == TOKEN_SCOPE_DEVICE
        or payload.get("token_type") == DEVICE_TOKEN_TYPE
        or "aud" in payload
    ):
        raise ValueError("Device tokens cannot be used as human access tokens")

    sub = payload.get("sub")
    tv = payload.get("tv")
    scope = payload.get("scope")
    jti = payload.get("jti")
    inst_id = payload.get("inst_id")

    if not isinstance(sub, str) or not sub.strip():
        raise ValueError("Invalid sub claim")
    try:
        int(sub)
    except ValueError as exc:
        raise ValueError("sub claim must be a numeric user ID string") from exc

    if isinstance(tv, bool) or not isinstance(tv, int):
        raise ValueError("Invalid tv claim")
    if scope not in VALID_TOKEN_SCOPES:
        raise ValueError("Invalid scope claim")
    if not isinstance(jti, str) or not jti.strip():
        raise ValueError("Invalid jti claim")

    if scope == TOKEN_SCOPE_TENANT:
        if isinstance(inst_id, bool) or not isinstance(inst_id, int):
            raise ValueError("Invalid inst_id claim for tenant scope")
    elif inst_id is not None:
        raise ValueError("Unexpected inst_id claim for non-tenant scope")

    return payload


def create_device_access_token(
    device_id: int,
    institute_id: int,
    credential_version: int,
    expires_minutes: Optional[int] = None,
) -> str:
    """Create a short-lived, audience-bound JWT exclusively for an active device."""
    now = datetime.now(timezone.utc)
    ttl_minutes = (
        expires_minutes if expires_minutes is not None else DEVICE_TOKEN_EXPIRE_MINUTES
    )
    expire = now + timedelta(minutes=ttl_minutes)

    to_encode = {
        "sub": str(device_id),
        "inst_id": int(institute_id),
        "scope": TOKEN_SCOPE_DEVICE,
        "token_type": DEVICE_TOKEN_TYPE,
        "aud": DEVICE_TOKEN_AUDIENCE,
        "iss": JWT_ISSUER,
        "cv": int(credential_version),
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
        "jti": uuid4().hex,
    }
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_device_access_token(token: str) -> dict:
    """Decode and strictly validate a device access JWT."""
    payload = jwt.decode(
        token,
        SECRET_KEY,
        algorithms=[ALGORITHM],
        audience=DEVICE_TOKEN_AUDIENCE,
        issuer=JWT_ISSUER,
    )

    sub = payload.get("sub")
    inst_id = payload.get("inst_id")
    cv = payload.get("cv")
    scope = payload.get("scope")
    token_type = payload.get("token_type")
    jti = payload.get("jti")

    if not isinstance(sub, str) or not sub.strip():
        raise ValueError("Invalid sub claim")
    try:
        int(sub)
    except ValueError as exc:
        raise ValueError("sub claim must be a numeric device ID string") from exc

    if isinstance(inst_id, bool) or not isinstance(inst_id, int):
        raise ValueError("Invalid inst_id claim")
    if isinstance(cv, bool) or not isinstance(cv, int):
        raise ValueError("Invalid cv claim")
    if scope != TOKEN_SCOPE_DEVICE:
        raise ValueError("Invalid scope claim for device token")
    if token_type != DEVICE_TOKEN_TYPE:
        raise ValueError("Invalid token_type claim for device token")
    if not isinstance(jti, str) or not jti.strip():
        raise ValueError("Invalid jti claim")

    return payload
