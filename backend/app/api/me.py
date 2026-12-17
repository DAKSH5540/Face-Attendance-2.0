from app.core.auth import TOKEN_SCOPE_PLATFORM, TOKEN_SCOPE_TENANT
from app.core.dependencies import (
    get_current_user,
    get_platform_super_admin,
    get_tenant_context,
    get_token_payload,
)
from app.database.session import get_db
from app.models.user import User
from app.schemas.auth import MeResponse
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

router = APIRouter()


@router.get("/me", response_model=MeResponse)
def get_me(
    payload: dict = Depends(get_token_payload),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    scope = payload.get("scope")

    if scope == TOKEN_SCOPE_PLATFORM:
        super_admin = get_platform_super_admin(payload=payload, user=user)
        return MeResponse(
            id=super_admin.id,
            name=super_admin.name,
            email=super_admin.email,
            scope=TOKEN_SCOPE_PLATFORM,
            is_platform_super_admin=True,
            role="PLATFORM_SUPER_ADMIN",
        )

    if scope == TOKEN_SCOPE_TENANT:
        ctx = get_tenant_context(payload=payload, user=user, db=db)
        return MeResponse(
            id=ctx.user.id,
            name=ctx.user.name,
            email=ctx.user.email,
            scope=TOKEN_SCOPE_TENANT,
            is_platform_super_admin=ctx.user.is_platform_super_admin,
            institute_id=ctx.institute_id,
            institute_name=ctx.institute.name,
            role=ctx.role,
        )

    raise HTTPException(status_code=401, detail="Invalid token scope")
