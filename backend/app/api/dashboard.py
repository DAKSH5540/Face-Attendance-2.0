from app.core.dependencies import TenantContext, get_tenant_context
from app.database.session import get_db
from app.schemas.dashboard import DashboardResponse
from app.services.dashboard_service import get_dashboard_stats
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

router = APIRouter()


@router.get("/dashboard", response_model=DashboardResponse)
def get_dashboard(
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    stats = get_dashboard_stats(
        db=db,
        institute_id=ctx.institute_id,
        institute_timezone=ctx.institute.timezone,
    )

    return stats
