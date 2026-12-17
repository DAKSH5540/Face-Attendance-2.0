from app.core.dependencies import TenantContext, require_roles
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.institute import Institute
from app.schemas.institute import (
    InstituteProfileResponse,
    InstituteProfileUpdate,
)
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

router = APIRouter()


def _get_tenant_institute_or_404(db: Session, institute_id: int) -> Institute:
    institute = db.query(Institute).filter(Institute.id == institute_id).first()
    if not institute:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Institute not found",
        )
    return institute


@router.get("/institute/profile", response_model=InstituteProfileResponse)
def get_institute_profile(
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    return _get_tenant_institute_or_404(db, ctx.institute_id)


@router.put("/institute/profile", response_model=InstituteProfileResponse)
def update_institute_profile(
    payload: InstituteProfileUpdate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    institute = _get_tenant_institute_or_404(db, ctx.institute_id)

    institute.name = payload.name
    institute.email = payload.email
    institute.phone = payload.phone
    institute.address = payload.address
    institute.timezone = payload.timezone

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="INSTITUTE_PROFILE_UPDATED",
            entity_type="institute",
            entity_id=str(institute.id),
            details={"updated_fields": ["name", "email", "phone", "address", "timezone"]},
        )
    )
    db.commit()
    db.refresh(institute)
    return institute
