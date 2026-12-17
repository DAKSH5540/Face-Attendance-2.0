
from dataclasses import dataclass
import secrets
from typing import Optional

from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_SELECT,
    TOKEN_SCOPE_TENANT,
    decode_access_token,
    decode_device_access_token,
)
from app.core.config import AUTH_COOKIE_NAME, CSRF_COOKIE_NAME
from app.database.session import get_db
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from sqlalchemy.orm import Session

bearer_scheme = HTTPBearer()
optional_bearer_scheme = HTTPBearer(auto_error=False)
_CSRF_PROTECTED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

VALID_MEMBERSHIP_ROLES = (
    "INSTITUTE_ADMIN",
    "TEACHER",
    "ATTENDANCE_OPERATOR",
    "VIEWER",
)


@dataclass(frozen=True)
class TenantContext:
    user: User
    institute: Institute
    membership: InstituteMembership
    institute_id: int
    role: str


def get_token_payload(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_bearer_scheme),
) -> dict:
    """Decode and validate a human JWT from Bearer header or HttpOnly cookie (with CSRF check)."""
    raw_token: Optional[str] = None
    if credentials is not None and credentials.credentials:
        raw_token = credentials.credentials
    else:
        cookie_token = request.cookies.get(AUTH_COOKIE_NAME)
        if cookie_token:
            if request.method.upper() in _CSRF_PROTECTED_METHODS:
                csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME) or ""
                csrf_header = request.headers.get("x-csrf-token") or ""
                if not csrf_cookie or not csrf_header or not secrets.compare_digest(csrf_cookie, csrf_header):
                    raise HTTPException(status_code=403, detail="CSRF validation failed")
            raw_token = cookie_token

    if not raw_token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        return decode_access_token(raw_token)
    except (JWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Token")


def get_current_user(
    payload: dict = Depends(get_token_payload),
    db: Session = Depends(get_db),
) -> User:
    """Resolve authenticated global User and verify active status and token_version."""
    if payload.get("scope") == TOKEN_SCOPE_SELECT:
        raise HTTPException(status_code=401, detail="Invalid token scope")

    user_id = int(payload["sub"])
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User account is inactive")
    if user.token_version != payload["tv"]:
        raise HTTPException(status_code=401, detail="Token has been invalidated")

    return user


def get_tenant_context(
    payload: dict = Depends(get_token_payload),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TenantContext:
    """Validate tenant-scoped JWT against approved institute and active DB membership."""
    if payload.get("scope") != TOKEN_SCOPE_TENANT:
        raise HTTPException(status_code=403, detail="Tenant-scoped token required")

    institute_id = payload["inst_id"]
    institute = db.query(Institute).filter(Institute.id == institute_id).first()
    if not institute:
        raise HTTPException(status_code=403, detail="Institute not found")
    if institute.status != "APPROVED":
        raise HTTPException(
            status_code=403,
            detail=f"Institute is not approved (status: {institute.status})",
        )

    membership = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.user_id == user.id,
            InstituteMembership.institute_id == institute.id,
        )
        .first()
    )
    if not membership or not membership.is_active:
        raise HTTPException(status_code=403, detail="Active institute membership required")

    return TenantContext(
        user=user,
        institute=institute,
        membership=membership,
        institute_id=institute.id,
        role=membership.role,
    )


def get_platform_super_admin(
    payload: dict = Depends(get_token_payload),
    user: User = Depends(get_current_user),
) -> User:
    """Require a platform-scoped token belonging to an active Platform Super Admin."""
    if payload.get("scope") != TOKEN_SCOPE_PLATFORM:
        raise HTTPException(status_code=403, detail="Platform-scoped token required")
    if not user.is_platform_super_admin:
        raise HTTPException(status_code=403, detail="Platform Super Admin privileges required")
    return user


def require_roles(*allowed_roles: str):
    """Dependency factory enforcing that TenantContext.role is in allowed_roles."""
    invalid = [r for r in allowed_roles if r not in VALID_MEMBERSHIP_ROLES]
    if invalid:
        raise ValueError(f"Unsupported membership role(s): {invalid}")

    def _role_dependency(
        ctx: TenantContext = Depends(get_tenant_context),
    ) -> TenantContext:
        if ctx.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return ctx

    return _role_dependency


@dataclass(frozen=True)
class DeviceContext:
    device: Device
    institute: Institute
    device_id: int
    institute_id: int
    device_identifier: str
    credential_version: int


def get_device_context(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> DeviceContext:
    """Validate a device-scoped JWT against an active device and approved institute."""
    try:
        payload = decode_device_access_token(credentials.credentials)
    except (JWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Device Token")

    device_id = int(payload["sub"])
    inst_id = payload["inst_id"]

    device = (
        db.query(Device)
        .filter(Device.id == device_id, Device.institute_id == inst_id)
        .first()
    )
    if not device:
        raise HTTPException(status_code=401, detail="Device not found")
    if device.status != "ACTIVE" or device.revoked_at is not None or device.credential_hash is None:
        raise HTTPException(
            status_code=403,
            detail=f"Device is not active (status: {device.status})",
        )
    if device.credential_version != payload["cv"]:
        raise HTTPException(status_code=401, detail="Device token has been invalidated")

    institute = db.query(Institute).filter(Institute.id == device.institute_id).first()
    if not institute or institute.status != "APPROVED":
        raise HTTPException(status_code=403, detail="Institute is not approved")

    return DeviceContext(
        device=device,
        institute=institute,
        device_id=device.id,
        institute_id=device.institute_id,
        device_identifier=device.device_identifier,
        credential_version=device.credential_version,
    )
