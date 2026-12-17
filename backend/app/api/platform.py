from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, Optional

from app.core.dependencies import get_platform_super_admin
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.platform import (
    InstituteDetailResponse,
    InstituteListItem,
    InstituteReasonRequest,
    InstituteStatusChangeResponse,
    PlatformAuditLogItem,
    PlatformAuditLogListResponse,
)
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

router = APIRouter()


def _get_institute_or_404(db: Session, institute_id: int) -> Institute:
    institute = db.query(Institute).filter(Institute.id == institute_id).first()
    if not institute:
        raise HTTPException(status_code=404, detail="Institute not found")
    return institute


def _transition_institute_status(
    db: Session,
    super_admin: User,
    institute_id: int,
    expected_status: str,
    new_status: str,
    action: str,
    reason: Optional[str] = None,
) -> Institute:
    institute = _get_institute_or_404(db, institute_id)
    if institute.status != expected_status:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Invalid state transition: institute status is {institute.status}, "
                f"expected {expected_status}"
            ),
        )

    now_utc = datetime.now(timezone.utc)
    previous_status = institute.status
    institute.status = new_status

    if new_status == "APPROVED" and previous_status == "PENDING":
        institute.approved_by = super_admin.id
        institute.approved_at = now_utc
        institute.rejection_reason = None
    elif new_status == "APPROVED" and previous_status == "SUSPENDED":
        institute.rejection_reason = None
    elif new_status in ("REJECTED", "SUSPENDED"):
        institute.rejection_reason = reason

    details = {"previous_status": previous_status, "new_status": new_status}
    if reason:
        details["reason"] = reason

    try:
        db.add(
            AuditLog(
                institute_id=institute.id,
                actor_user_id=super_admin.id,
                action=action,
                entity_type="institute",
                entity_id=str(institute.id),
                details=details,
            )
        )
        db.commit()
        db.refresh(institute)
    except Exception:
        db.rollback()
        raise

    return institute


@router.get("/institutes", response_model=list[InstituteListItem])
def list_institutes(
    status: Optional[Literal["PENDING", "APPROVED", "REJECTED", "SUSPENDED"]] = Query(
        default=None
    ),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    query = db.query(Institute)
    if status is not None:
        query = query.filter(Institute.status == status)

    offset = (page - 1) * limit
    institutes = (
        query.order_by(Institute.id.desc()).offset(offset).limit(limit).all()
    )
    return [
        InstituteListItem(
            id=inst.id,
            name=inst.name,
            slug=inst.slug,
            email=inst.email,
            status=inst.status,
            created_at=inst.created_at,
            approved_at=inst.approved_at,
        )
        for inst in institutes
    ]


@router.get("/institutes/{institute_id}", response_model=InstituteDetailResponse)
def get_institute_detail(
    institute_id: int,
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    institute = _get_institute_or_404(db, institute_id)
    total_memberships = (
        db.query(InstituteMembership)
        .filter(InstituteMembership.institute_id == institute.id)
        .count()
    )
    active_memberships = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.institute_id == institute.id,
            InstituteMembership.is_active == True,
        )
        .count()
    )
    return InstituteDetailResponse(
        id=institute.id,
        name=institute.name,
        slug=institute.slug,
        email=institute.email,
        phone=institute.phone,
        address=institute.address,
        timezone=institute.timezone,
        status=institute.status,
        approved_by=institute.approved_by,
        approved_at=institute.approved_at,
        rejection_reason=institute.rejection_reason,
        created_at=institute.created_at,
        updated_at=institute.updated_at,
        total_memberships=total_memberships,
        active_memberships=active_memberships,
    )


@router.post(
    "/institutes/{institute_id}/approve",
    response_model=InstituteStatusChangeResponse,
)
def approve_institute(
    institute_id: int,
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    inst = _transition_institute_status(
        db=db,
        super_admin=super_admin,
        institute_id=institute_id,
        expected_status="PENDING",
        new_status="APPROVED",
        action="INSTITUTE_APPROVED",
    )
    return InstituteStatusChangeResponse(
        id=inst.id,
        name=inst.name,
        slug=inst.slug,
        status=inst.status,
        approved_by=inst.approved_by,
        approved_at=inst.approved_at,
        rejection_reason=inst.rejection_reason,
        message="Institute approved successfully.",
    )


@router.post(
    "/institutes/{institute_id}/reject",
    response_model=InstituteStatusChangeResponse,
)
def reject_institute(
    institute_id: int,
    payload: InstituteReasonRequest,
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    inst = _transition_institute_status(
        db=db,
        super_admin=super_admin,
        institute_id=institute_id,
        expected_status="PENDING",
        new_status="REJECTED",
        action="INSTITUTE_REJECTED",
        reason=payload.reason,
    )
    return InstituteStatusChangeResponse(
        id=inst.id,
        name=inst.name,
        slug=inst.slug,
        status=inst.status,
        approved_by=inst.approved_by,
        approved_at=inst.approved_at,
        rejection_reason=inst.rejection_reason,
        message="Institute rejected.",
    )


@router.post(
    "/institutes/{institute_id}/suspend",
    response_model=InstituteStatusChangeResponse,
)
def suspend_institute(
    institute_id: int,
    payload: InstituteReasonRequest,
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    inst = _transition_institute_status(
        db=db,
        super_admin=super_admin,
        institute_id=institute_id,
        expected_status="APPROVED",
        new_status="SUSPENDED",
        action="INSTITUTE_SUSPENDED",
        reason=payload.reason,
    )
    return InstituteStatusChangeResponse(
        id=inst.id,
        name=inst.name,
        slug=inst.slug,
        status=inst.status,
        approved_by=inst.approved_by,
        approved_at=inst.approved_at,
        rejection_reason=inst.rejection_reason,
        message="Institute suspended.",
    )


@router.post(
    "/institutes/{institute_id}/reactivate",
    response_model=InstituteStatusChangeResponse,
)
def reactivate_institute(
    institute_id: int,
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    inst = _transition_institute_status(
        db=db,
        super_admin=super_admin,
        institute_id=institute_id,
        expected_status="SUSPENDED",
        new_status="APPROVED",
        action="INSTITUTE_REACTIVATED",
    )
    return InstituteStatusChangeResponse(
        id=inst.id,
        name=inst.name,
        slug=inst.slug,
        status=inst.status,
        approved_by=inst.approved_by,
        approved_at=inst.approved_at,
        rejection_reason=inst.rejection_reason,
        message="Institute reactivated.",
    )


_SENSITIVE_AUDIT_KEYS = (
    "password",
    "secret",
    "token",
    "credential",
    "embedding",
    "image",
    "private_key",
)


def _sanitize_audit_details(value: Any) -> Any:
    """Recursively redact any sensitive keys from audit metadata before API serialization."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(term in key_lower for term in _SENSITIVE_AUDIT_KEYS):
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = _sanitize_audit_details(v)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_audit_details(item) for item in value]
    return value


@router.get("/audit-logs", response_model=PlatformAuditLogListResponse)
def list_platform_audit_logs(
    action: Optional[str] = Query(default=None),
    institute_id: Optional[int] = Query(default=None, ge=1),
    actor_type: Optional[Literal["user", "device"]] = Query(default=None),
    actor_id: Optional[int] = Query(default=None, ge=1),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    super_admin: User = Depends(get_platform_super_admin),
    db: Session = Depends(get_db),
):
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(
            status_code=400, detail="date_from must be less than or equal to date_to"
        )

    query = (
        db.query(
            AuditLog,
            Institute.name.label("institute_name"),
            User.email.label("actor_user_email"),
            Device.device_identifier.label("actor_device_identifier"),
        )
        .outerjoin(Institute, Institute.id == AuditLog.institute_id)
        .outerjoin(User, User.id == AuditLog.actor_user_id)
        .outerjoin(
            Device,
            (Device.id == AuditLog.actor_device_id)
            & (Device.institute_id == AuditLog.institute_id),
        )
    )

    if action and action.strip():
        query = query.filter(AuditLog.action.ilike(f"%{action.strip()}%"))
    if institute_id is not None:
        query = query.filter(AuditLog.institute_id == institute_id)
    if actor_type == "user":
        query = query.filter(AuditLog.actor_user_id.isnot(None))
        if actor_id is not None:
            query = query.filter(AuditLog.actor_user_id == actor_id)
    elif actor_type == "device":
        query = query.filter(AuditLog.actor_device_id.isnot(None))
        if actor_id is not None:
            query = query.filter(AuditLog.actor_device_id == actor_id)
    elif actor_id is not None:
        query = query.filter(
            or_(
                AuditLog.actor_user_id == actor_id,
                AuditLog.actor_device_id == actor_id,
            )
        )

    if date_from is not None:
        start_dt = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
        query = query.filter(AuditLog.created_at >= start_dt)
    if date_to is not None:
        end_dt = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
        query = query.filter(AuditLog.created_at < end_dt)

    total = query.count()
    offset = (page - 1) * limit
    rows = (
        query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = [
        PlatformAuditLogItem(
            id=log.id,
            institute_id=log.institute_id,
            institute_name=inst_name,
            actor_user_id=log.actor_user_id,
            actor_user_email=user_email,
            actor_device_id=log.actor_device_id,
            actor_device_identifier=dev_ident,
            action=log.action,
            entity_type=log.entity_type,
            entity_id=log.entity_id,
            details=_sanitize_audit_details(log.details),
            created_at=log.created_at,
        )
        for log, inst_name, user_email, dev_ident in rows
    ]

    return PlatformAuditLogListResponse(
        items=items,
        total=total,
        page=page,
        limit=limit,
    )
