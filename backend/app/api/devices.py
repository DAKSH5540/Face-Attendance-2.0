from datetime import datetime, timedelta, timezone
from typing import Optional

from app.core.dependencies import TenantContext, require_roles
from app.core.rate_limit import SlidingWindowRateLimiter, resolve_client_ip
from app.core.tokens import generate_secure_token, hash_token
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.device_enrollment import DeviceEnrollment
from app.models.institute import Institute
from app.schemas.device import (
    DeviceActionReasonRequest,
    DeviceCredentialResponse,
    DeviceEnrollmentCreateRequest,
    DeviceEnrollmentCreateResponse,
    DeviceEnrollRequest,
    DeviceEnrollResponse,
    DeviceStatus,
    DeviceSummary,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

router = APIRouter()

_enroll_rate_limiter = SlidingWindowRateLimiter(
    name="device_enroll",
    limit=10,
    window_seconds=60.0,
    detail="Too many enrollment attempts. Please try again later.",
)


def reset_enroll_rate_limiter() -> None:
    """Clear enrollment rate-limit counters (for isolated tests)."""
    _enroll_rate_limiter.reset()


def _enforce_enroll_rate_limit(client_ip: str) -> None:
    _enroll_rate_limiter.enforce(client_ip)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_institute_device_or_404(
    db: Session, institute_id: int, device_id: int, *, for_update: bool = False
) -> Device:
    query = db.query(Device).filter(
        Device.id == device_id, Device.institute_id == institute_id
    )
    if for_update:
        query = query.with_for_update()
    device = query.first()
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Device not found"
        )
    return device


@router.post(
    "/devices/enrollments",
    response_model=DeviceEnrollmentCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_device_enrollment(
    payload: DeviceEnrollmentCreateRequest,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    raw_code, code_hash = generate_secure_token()
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=payload.expires_in_minutes
    )

    enrollment = DeviceEnrollment(
        institute_id=ctx.institute_id,
        code_hash=code_hash,
        device_name_hint=payload.device_name_hint,
        created_by=ctx.user.id,
        expires_at=expires_at,
    )
    db.add(enrollment)
    db.flush()

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_ENROLLMENT_CREATED",
            entity_type="device_enrollment",
            entity_id=str(enrollment.id),
            details={"expires_at": expires_at.isoformat()},
        )
    )
    db.commit()
    db.refresh(enrollment)

    return DeviceEnrollmentCreateResponse(
        id=enrollment.id,
        institute_id=enrollment.institute_id,
        enrollment_code=raw_code,
        device_name_hint=enrollment.device_name_hint,
        expires_at=enrollment.expires_at,
    )


@router.post(
    "/devices/enroll",
    response_model=DeviceEnrollResponse,
    status_code=status.HTTP_201_CREATED,
)
def enroll_device(
    payload: DeviceEnrollRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    client_ip = resolve_client_ip(request)
    _enforce_enroll_rate_limit(client_ip)

    code_hash = hash_token(payload.enrollment_code)
    enrollment = (
        db.query(DeviceEnrollment)
        .filter(DeviceEnrollment.code_hash == code_hash)
        .with_for_update()
        .first()
    )
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invalid enrollment code",
        )
    if enrollment.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enrollment code has been revoked",
        )
    if enrollment.used_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Enrollment code has already been used",
        )

    now_utc = datetime.now(timezone.utc)
    if _as_utc(enrollment.expires_at) <= now_utc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enrollment code has expired",
        )

    institute = (
        db.query(Institute).filter(Institute.id == enrollment.institute_id).first()
    )
    if not institute or institute.status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institute is not approved",
        )

    existing_device = (
        db.query(Device)
        .filter(
            Device.institute_id == enrollment.institute_id,
            Device.device_identifier == payload.device_identifier,
        )
        .first()
    )
    if existing_device:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Device identifier already registered in this institute",
        )

    device = Device(
        institute_id=enrollment.institute_id,
        device_name=payload.device_name,
        device_identifier=payload.device_identifier,
        credential_hash=None,
        credential_version=1,
        status="PENDING",
        created_by=enrollment.created_by,
    )
    db.add(device)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Device identifier already registered in this institute",
        )

    enrollment.used_at = now_utc
    enrollment.device_id = device.id

    if enrollment.created_by is not None:
        db.add(
            AuditLog(
                institute_id=enrollment.institute_id,
                actor_user_id=enrollment.created_by,
                actor_device_id=None,
                action="DEVICE_ENROLLED",
                entity_type="device",
                entity_id=str(device.id),
                details={
                    "device_identifier": device.device_identifier,
                    "enrollment_id": enrollment.id,
                    "initiated_via": "public_enrollment",
                },
            )
        )
    db.commit()
    db.refresh(device)

    return DeviceEnrollResponse(
        id=device.id,
        institute_id=device.institute_id,
        device_identifier=device.device_identifier,
        device_name=device.device_name,
        status=device.status,
    )


@router.get("/devices", response_model=list[DeviceSummary])
def list_devices(
    device_status: Optional[DeviceStatus] = Query(default=None, alias="status"),
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    query = db.query(Device).filter(Device.institute_id == ctx.institute_id)
    if device_status is not None:
        query = query.filter(Device.status == device_status)
    return query.order_by(Device.id.asc()).all()


@router.get("/devices/{device_id}", response_model=DeviceSummary)
def get_device(
    device_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    return _get_institute_device_or_404(db, ctx.institute_id, device_id)


@router.post("/devices/{device_id}/approve", response_model=DeviceCredentialResponse)
def approve_device(
    device_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    device = _get_institute_device_or_404(
        db, ctx.institute_id, device_id, for_update=True
    )
    if device.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only PENDING devices can be approved (current status: {device.status})",
        )

    raw_secret, secret_hash = generate_secure_token()
    device.credential_hash = secret_hash
    device.credential_version = 1
    device.status = "ACTIVE"

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_APPROVED",
            entity_type="device",
            entity_id=str(device.id),
            details={"credential_version": device.credential_version},
        )
    )
    db.commit()
    db.refresh(device)

    return DeviceCredentialResponse(
        device=DeviceSummary.model_validate(device),
        device_secret=raw_secret,
    )


@router.post("/devices/{device_id}/suspend", response_model=DeviceSummary)
def suspend_device(
    device_id: int,
    payload: Optional[DeviceActionReasonRequest] = None,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    device = _get_institute_device_or_404(
        db, ctx.institute_id, device_id, for_update=True
    )
    if device.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only ACTIVE devices can be suspended (current status: {device.status})",
        )

    device.status = "SUSPENDED"
    device.credential_version += 1

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_SUSPENDED",
            entity_type="device",
            entity_id=str(device.id),
            details={
                "reason": payload.reason if payload else None,
                "credential_version": device.credential_version,
            },
        )
    )
    db.commit()
    db.refresh(device)
    return device


@router.post("/devices/{device_id}/reactivate", response_model=DeviceSummary)
def reactivate_device(
    device_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    device = _get_institute_device_or_404(
        db, ctx.institute_id, device_id, for_update=True
    )
    if device.status != "SUSPENDED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only SUSPENDED devices can be reactivated (current status: {device.status})",
        )

    device.status = "ACTIVE"

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_REACTIVATED",
            entity_type="device",
            entity_id=str(device.id),
            details={"credential_version": device.credential_version},
        )
    )
    db.commit()
    db.refresh(device)
    return device


@router.post("/devices/{device_id}/revoke", response_model=DeviceSummary)
def revoke_device(
    device_id: int,
    payload: Optional[DeviceActionReasonRequest] = None,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    device = _get_institute_device_or_404(
        db, ctx.institute_id, device_id, for_update=True
    )
    if device.status == "REVOKED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Device is already revoked",
        )

    device.status = "REVOKED"
    device.revoked_at = datetime.now(timezone.utc)
    device.credential_hash = None
    device.credential_version += 1

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_REVOKED",
            entity_type="device",
            entity_id=str(device.id),
            details={
                "reason": payload.reason if payload else None,
                "credential_version": device.credential_version,
            },
        )
    )
    db.commit()
    db.refresh(device)
    return device


@router.post(
    "/devices/{device_id}/rotate-secret",
    response_model=DeviceCredentialResponse,
)
def rotate_device_secret(
    device_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    device = _get_institute_device_or_404(
        db, ctx.institute_id, device_id, for_update=True
    )
    if device.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only ACTIVE devices can rotate secrets (current status: {device.status})",
        )

    raw_secret, secret_hash = generate_secure_token()
    device.credential_hash = secret_hash
    device.credential_version += 1

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="DEVICE_SECRET_ROTATED",
            entity_type="device",
            entity_id=str(device.id),
            details={"credential_version": device.credential_version},
        )
    )
    db.commit()
    db.refresh(device)

    return DeviceCredentialResponse(
        device=DeviceSummary.model_validate(device),
        device_secret=raw_secret,
    )
