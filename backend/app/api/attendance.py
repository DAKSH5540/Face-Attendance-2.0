from datetime import date
from typing import Optional

from app.core.dependencies import TenantContext, get_tenant_context, require_roles
from app.database.session import get_db
from app.schemas.attendance import (
    AttendanceAnalyticsResponse,
    AttendanceFilterParams,
    AttendanceListResponse,
    AttendanceMarkRequest,
    AttendanceMarkResponse,
    AttendanceReportResponse,
    AttendanceStatusResponse,
    DailyAttendanceSummaryResponse,
    StudentAttendanceHistoryResponse,
)
from app.services.attendance_service import (
    InstituteNotApprovedError,
    InvalidDateRangeError,
    ResourceNotFoundError,
    StudentInactiveError,
    get_attendance_analytics,
    get_attendance_report,
    get_attendance_status_for_today,
    get_daily_attendance_summary,
    get_student_attendance_history,
    list_attendance,
    mark_attendance_for_tenant,
    stream_attendance_csv,
)
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

router = APIRouter()


def _handle_domain_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ResourceNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, (StudentInactiveError, InvalidDateRangeError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, InstituteNotApprovedError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Database error while processing attendance request",
    )


@router.post(
    "/attendance/mark",
    response_model=AttendanceMarkResponse,
    status_code=status.HTTP_201_CREATED,
)
def mark_attendance_endpoint(
    payload: AttendanceMarkRequest,
    ctx: TenantContext = Depends(
        require_roles("INSTITUTE_ADMIN", "TEACHER", "ATTENDANCE_OPERATOR")
    ),
    db: Session = Depends(get_db),
):
    if not payload.status:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Marking attendance with status=False is not supported",
        )

    try:
        result = mark_attendance_for_tenant(
            db,
            ctx.institute_id,
            payload.student_id,
            marked_by_user_id=ctx.user.id,
            client_event_id=payload.client_event_id,
            confidence_score=payload.confidence_score,
            status_value=payload.status,
        )
    except (
        ResourceNotFoundError,
        StudentInactiveError,
        InstituteNotApprovedError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)

    outcome = result["outcome"]
    if outcome == "CREATED":
        http_status = status.HTTP_201_CREATED
    elif outcome == "EVENT_ID_PAYLOAD_MISMATCH":
        http_status = status.HTTP_409_CONFLICT
    else:
        http_status = status.HTTP_200_OK

    response_model = AttendanceMarkResponse(**result)
    return JSONResponse(status_code=http_status, content=jsonable_encoder(response_model))


@router.get(
    "/attendance/status/{student_id}",
    response_model=AttendanceStatusResponse,
)
def get_attendance_status_endpoint(
    student_id: int,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    try:
        result = get_attendance_status_for_today(db, ctx.institute_id, student_id)
    except (
        ResourceNotFoundError,
        InstituteNotApprovedError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)
    return AttendanceStatusResponse(**result)


@router.get("/attendance", response_model=AttendanceListResponse)
def list_attendance_endpoint(
    attendance_date: Optional[date] = Query(default=None),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    class_id: Optional[int] = Query(default=None, gt=0),
    section_id: Optional[int] = Query(default=None, gt=0),
    student_id: Optional[int] = Query(default=None, gt=0),
    attendance_status: Optional[bool] = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    try:
        filters = AttendanceFilterParams(
            attendance_date=attendance_date,
            date_from=date_from,
            date_to=date_to,
            class_id=class_id,
            section_id=section_id,
            student_id=student_id,
            status=attendance_status,
            page=page,
            limit=limit,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.errors()[0]["msg"],
        )

    try:
        result = list_attendance(
            db,
            ctx.institute_id,
            attendance_date=filters.attendance_date,
            date_from=filters.date_from,
            date_to=filters.date_to,
            class_id=filters.class_id,
            section_id=filters.section_id,
            student_id=filters.student_id,
            status_filter=filters.status,
            page=filters.page,
            limit=filters.limit,
        )
    except (
        ResourceNotFoundError,
        InvalidDateRangeError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)

    return AttendanceListResponse(**result)


@router.get(
    "/attendance/summary/daily",
    response_model=DailyAttendanceSummaryResponse,
)
def daily_attendance_summary_endpoint(
    target_date: Optional[date] = Query(default=None),
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    try:
        result = get_daily_attendance_summary(
            db, ctx.institute_id, target_date=target_date
        )
    except (
        ResourceNotFoundError,
        InstituteNotApprovedError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)
    return DailyAttendanceSummaryResponse(**result)


@router.get(
    "/attendance/students/{student_id}",
    response_model=StudentAttendanceHistoryResponse,
)
def student_attendance_history_endpoint(
    student_id: int,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    try:
        filters = AttendanceFilterParams(
            student_id=student_id,
            date_from=date_from,
            date_to=date_to,
            page=page,
            limit=limit,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.errors()[0]["msg"],
        )

    try:
        result = get_student_attendance_history(
            db,
            ctx.institute_id,
            student_id,
            date_from=filters.date_from,
            date_to=filters.date_to,
            page=filters.page,
            limit=filters.limit,
        )
    except (
        ResourceNotFoundError,
        InvalidDateRangeError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)
    return StudentAttendanceHistoryResponse(**result)


@router.get(
    "/attendance/reports",
    response_model=AttendanceReportResponse,
)
def attendance_reports_endpoint(
    date_from: date = Query(...),
    date_to: date = Query(...),
    class_id: Optional[int] = Query(default=None, gt=0),
    section_id: Optional[int] = Query(default=None, gt=0),
    ctx: TenantContext = Depends(
        require_roles("INSTITUTE_ADMIN", "TEACHER", "VIEWER")
    ),
    db: Session = Depends(get_db),
):
    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date_from must be <= date_to",
        )

    try:
        result = get_attendance_report(
            db,
            ctx.institute_id,
            date_from=date_from,
            date_to=date_to,
            class_id=class_id,
            section_id=section_id,
        )
    except (
        ResourceNotFoundError,
        InvalidDateRangeError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)
    return AttendanceReportResponse(**result)


@router.get(
    "/attendance/analytics",
    response_model=AttendanceAnalyticsResponse,
)
def attendance_analytics_endpoint(
    date_from: date = Query(...),
    date_to: date = Query(...),
    class_id: Optional[int] = Query(default=None, gt=0),
    section_id: Optional[int] = Query(default=None, gt=0),
    ctx: TenantContext = Depends(
        require_roles("INSTITUTE_ADMIN", "TEACHER", "VIEWER")
    ),
    db: Session = Depends(get_db),
):
    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date_from must be <= date_to",
        )

    try:
        result = get_attendance_analytics(
            db,
            ctx.institute_id,
            date_from=date_from,
            date_to=date_to,
            class_id=class_id,
            section_id=section_id,
        )
    except (
        ResourceNotFoundError,
        InvalidDateRangeError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)
    return AttendanceAnalyticsResponse(**result)


@router.get("/attendance/export")
def export_attendance_csv_endpoint(
    attendance_date: Optional[date] = Query(default=None),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    class_id: Optional[int] = Query(default=None, gt=0),
    section_id: Optional[int] = Query(default=None, gt=0),
    student_id: Optional[int] = Query(default=None, gt=0),
    attendance_status: Optional[bool] = Query(default=None, alias="status"),
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    try:
        filters = AttendanceFilterParams(
            attendance_date=attendance_date,
            date_from=date_from,
            date_to=date_to,
            class_id=class_id,
            section_id=section_id,
            student_id=student_id,
            status=attendance_status,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.errors()[0]["msg"],
        )

    try:
        stream = stream_attendance_csv(
            db,
            ctx.institute_id,
            attendance_date=filters.attendance_date,
            date_from=filters.date_from,
            date_to=filters.date_to,
            class_id=filters.class_id,
            section_id=filters.section_id,
            student_id=filters.student_id,
            status_filter=filters.status,
        )
    except (
        ResourceNotFoundError,
        InvalidDateRangeError,
        SQLAlchemyError,
    ) as exc:
        raise _handle_domain_error(exc)

    return StreamingResponse(
        stream,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="attendance_report.csv"',
            "Cache-Control": "private, no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )
