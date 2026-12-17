from datetime import datetime, timezone

from app.core.auth import create_device_access_token
from app.core.config import DEVICE_TOKEN_EXPIRE_MINUTES
from app.core.dependencies import DeviceContext, get_device_context
from app.core.rate_limit import SlidingWindowRateLimiter, resolve_client_ip
from app.core.recovery import RecoveryStatus, evaluate_recovery_state
from app.core.tokens import hash_token, verify_token_hash
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.institute import Institute
from app.schemas.device import (
    DeviceMeResponse,
    DeviceTokenRequest,
    DeviceTokenResponse,
)
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

router = APIRouter()

# Constant dummy hash for timing-safe fallback when no matching device exists.
_DUMMY_SECRET_HASH = hash_token("dummy-device-secret-constant-for-timing-mitigation")

_token_rate_limiter = SlidingWindowRateLimiter(
    name="device_auth_token",
    limit=20,
    window_seconds=60.0,
    detail="Too many authentication attempts. Please try again later.",
)


def reset_device_auth_rate_limiter() -> None:
    """Clear device token rate-limit counters (for isolated tests)."""
    _token_rate_limiter.reset()


def _enforce_token_rate_limit(key: str) -> None:
    _token_rate_limiter.enforce(key)


@router.post("/device/auth/token", response_model=DeviceTokenResponse)
def exchange_device_token(
    payload: DeviceTokenRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    client_ip = resolve_client_ip(request)
    _enforce_token_rate_limit(f"{client_ip}:{payload.institute_slug}:{payload.device_identifier}")

    institute = (
        db.query(Institute)
        .filter(Institute.slug == payload.institute_slug)
        .first()
    )
    device = None
    if institute is not None:
        device = (
            db.query(Device)
            .filter(
                Device.institute_id == institute.id,
                Device.device_identifier == payload.device_identifier,
            )
            .with_for_update()
            .first()
        )

    stored_hash = device.credential_hash if device and device.credential_hash else _DUMMY_SECRET_HASH
    secret_valid = verify_token_hash(payload.device_secret, stored_hash)

    if (
        institute is None
        or institute.status != "APPROVED"
        or device is None
        or device.status != "ACTIVE"
        or device.revoked_at is not None
        or device.credential_hash is None
        or not secret_valid
    ):
        if institute is not None and device is not None:
            db.add(
                AuditLog(
                    institute_id=institute.id,
                    actor_device_id=device.id,
                    action="DEVICE_AUTH_FAILED",
                    entity_type="device",
                    entity_id=str(device.id),
                    details={"device_status": device.status, "institute_status": institute.status},
                )
            )
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid device credentials",
        )

    now_utc = datetime.now(timezone.utc)
    device.last_seen_at = now_utc
    db.add(
        AuditLog(
            institute_id=institute.id,
            actor_device_id=device.id,
            action="DEVICE_AUTH_SUCCEEDED",
            entity_type="device",
            entity_id=str(device.id),
            details={"credential_version": device.credential_version},
        )
    )
    db.commit()

    access_token = create_device_access_token(
        device_id=device.id,
        institute_id=institute.id,
        credential_version=device.credential_version,
    )
    return DeviceTokenResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=DEVICE_TOKEN_EXPIRE_MINUTES * 60,
        device_id=device.id,
        institute_id=institute.id,
    )


@router.get("/device/me", response_model=DeviceMeResponse)
def get_device_me(
    ctx: DeviceContext = Depends(get_device_context),
):
    state = evaluate_recovery_state()
    manifest = state.manifest if state.status == RecoveryStatus.ACTIVE else None
    return DeviceMeResponse(
        device_id=ctx.device_id,
        institute_id=ctx.institute_id,
        device_identifier=ctx.device_identifier,
        device_name=ctx.device.device_name,
        status=ctx.device.status,
        credential_version=ctx.credential_version,
        recovery_status=state.status.value,
        recovery_generation=manifest.recovery_generation if manifest else None,
        recovery_point_utc=manifest.recovery_point_utc if manifest else None,
        replay_window_until_utc=manifest.replay_window_until_utc if manifest else None,
    )
