import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Optional

from app.schemas.face_embedding import (
    SUPPORTED_MODEL_VERSIONS as _SCHEMA_SUPPORTED_MODEL_VERSIONS,
    validate_embedding_vector,
)

from app.core.dependencies import DeviceContext, get_device_context
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.recovery import RecoveryStatus, evaluate_recovery_state
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.embedding_sync_change import (
    EMBEDDING_SYNC_LOCK_NAMESPACE,
    EmbeddingSyncChange,
)
from app.models.face_embedding import FaceEmbedding
from app.models.section import Section
from app.models.student import Student
from app.models.student_sync_change import (
    STUDENT_SYNC_LOCK_NAMESPACE,
    StudentSyncChange,
)
from app.schemas.device_sync import (
    DeviceAttendanceBatchRequest,
    DeviceAttendanceBatchResponse,
    DeviceAttendanceEventResult,
    DeviceAttendanceReconcileRequest,
    DeviceAttendanceReconcileResponse,
    DeviceEmbeddingChangeItem,
    DeviceEmbeddingChangesResponse,
    DeviceEmbeddingSnapshotItem,
    DeviceEmbeddingSnapshotResponse,
    DeviceStudentChangeItem,
    DeviceStudentChangesResponse,
    DeviceStudentSnapshotItem,
    DeviceStudentSnapshotResponse,
)
from app.services.attendance_service import (
    get_post_commit_ack_timestamp,
    record_device_attendance_event,
)
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, text
from sqlalchemy.orm import Session

router = APIRouter()
logger = logging.getLogger(__name__)

SUPPORTED_MODEL_VERSIONS = set(_SCHEMA_SUPPORTED_MODEL_VERSIONS.keys())

_sync_rate_limiter = SlidingWindowRateLimiter(
    name="device_sync",
    limit=60,
    window_seconds=60.0,
    detail="Too many synchronization requests. Please slow down.",
)


def reset_device_sync_rate_limiter() -> None:
    """Clear device sync rate-limit counters (for isolated tests)."""
    _sync_rate_limiter.reset()


def _enforce_sync_rate_limit(device_id: int) -> None:
    _sync_rate_limiter.enforce(str(device_id))


def _validate_model_version(model_version: str) -> str:
    cleaned = model_version.strip()
    if cleaned not in SUPPORTED_MODEL_VERSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported model_version '{model_version}'. "
                f"Supported versions: {sorted(SUPPORTED_MODEL_VERSIONS)}"
            ),
        )
    return cleaned


def _acquire_embedding_sync_shared_lock(db: Session, institute_id: int) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock_shared(:ns, :institute_id)"),
            {"ns": EMBEDDING_SYNC_LOCK_NAMESPACE, "institute_id": institute_id},
        )


def _acquire_student_sync_shared_lock(db: Session, institute_id: int) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock_shared(:ns, :institute_id)"),
            {"ns": STUDENT_SYNC_LOCK_NAMESPACE, "institute_id": institute_id},
        )


_RECONCILE_ADMIN_REVIEW_OUTCOMES = frozenset(
    {"INVALID_STUDENT", "EVENT_ID_PAYLOAD_MISMATCH", "ALREADY_MARKED_TODAY", "INVALID_TIMESTAMP"}
)


def _process_device_attendance_events(
    db: Session,
    *,
    ctx: DeviceContext,
    events: list,
    audit_action: str,
    audit_entity_type: str,
    audit_entity_id: str,
    extra_audit_details: Optional[dict] = None,
    flag_admin_review: bool = False,
) -> tuple[list[DeviceAttendanceEventResult], datetime]:
    results: list[DeviceAttendanceEventResult] = []
    outcome_counts: Counter[str] = Counter()

    for evt in events:
        res = record_device_attendance_event(
            db,
            institute_id=ctx.institute_id,
            device_id=ctx.device_id,
            client_event_id=evt.client_event_id,
            student_id=evt.student_id,
            device_event_time=evt.device_event_time,
            confidence_score=evt.confidence_score,
        )
        outcome = res["outcome"]
        outcome_counts[outcome] += 1
        results.append(
            DeviceAttendanceEventResult(
                client_event_id=evt.client_event_id,
                student_id=evt.student_id,
                success=res["success"],
                outcome=outcome,
                message=res["message"],
                attendance_id=res["attendance_id"],
                attendance_date=res["attendance_date"],
                check_in_time=res["check_in_time"],
                server_received_at=res["server_received_at"],
                requires_admin_review=(
                    flag_admin_review and outcome in _RECONCILE_ADMIN_REVIEW_OUTCOMES
                ),
            )
        )

    details = {
        "total_received": len(events),
        "outcome_counts": dict(outcome_counts),
    }
    if extra_audit_details:
        details.update(extra_audit_details)

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_device_id=ctx.device_id,
            action=audit_action,
            entity_type=audit_entity_type,
            entity_id=audit_entity_id,
            details=details,
        )
    )
    db.commit()
    server_ack_at_utc = get_post_commit_ack_timestamp(db)
    return results, server_ack_at_utc


@router.post("/device/attendance/batch", response_model=DeviceAttendanceBatchResponse)
def sync_device_attendance_batch(
    payload: DeviceAttendanceBatchRequest,
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    _enforce_sync_rate_limit(ctx.device_id)

    results, server_ack_at_utc = _process_device_attendance_events(
        db,
        ctx=ctx,
        events=payload.events,
        audit_action="DEVICE_ATTENDANCE_BATCH_SYNCED",
        audit_entity_type="attendance_batch",
        audit_entity_id=str(ctx.device_id),
        flag_admin_review=False,
    )

    return DeviceAttendanceBatchResponse(
        device_id=ctx.device_id,
        institute_id=ctx.institute_id,
        total_received=len(payload.events),
        server_ack_at_utc=server_ack_at_utc,
        results=results,
    )


@router.post("/device/attendance/reconcile", response_model=DeviceAttendanceReconcileResponse)
def reconcile_device_attendance(
    payload: DeviceAttendanceReconcileRequest,
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    _enforce_sync_rate_limit(ctx.device_id)

    state = evaluate_recovery_state()
    if state.status != RecoveryStatus.ACTIVE or state.manifest is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active recovery generation",
        )
    if payload.recovery_generation != state.manifest.recovery_generation:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Recovery generation mismatch or superseded",
        )
    if datetime.now(timezone.utc) > state.manifest.replay_window_until_utc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Recovery replay window has expired",
        )

    results, server_ack_at_utc = _process_device_attendance_events(
        db,
        ctx=ctx,
        events=payload.events,
        audit_action="DEVICE_ATTENDANCE_RECONCILED",
        audit_entity_type="recovery_reconciliation",
        audit_entity_id=payload.recovery_generation,
        extra_audit_details={
            "device_id": ctx.device_id,
            "recovery_generation": payload.recovery_generation,
        },
        flag_admin_review=True,
    )

    return DeviceAttendanceReconcileResponse(
        device_id=ctx.device_id,
        institute_id=ctx.institute_id,
        recovery_generation=payload.recovery_generation,
        total_received=len(payload.events),
        server_ack_at_utc=server_ack_at_utc,
        results=results,
    )


@router.get(
    "/device/embeddings/snapshot",
    response_model=DeviceEmbeddingSnapshotResponse,
)
def get_device_embeddings_snapshot(
    model_version: str = Query(default="dlib-128d"),
    after_student_id: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    snapshot_cursor: Optional[int] = Query(default=None, ge=0),
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    validated_version = _validate_model_version(model_version)
    _enforce_sync_rate_limit(ctx.device_id)

    _acquire_embedding_sync_shared_lock(db, ctx.institute_id)

    if snapshot_cursor is None:
        snapshot_cursor = (
            db.query(func.coalesce(func.max(EmbeddingSyncChange.id), 0))
            .filter(EmbeddingSyncChange.institute_id == ctx.institute_id)
            .scalar()
            or 0
        )

    rows = (
        db.query(FaceEmbedding)
        .join(
            Student,
            (Student.id == FaceEmbedding.student_id)
            & (Student.institute_id == FaceEmbedding.institute_id),
        )
        .filter(
            FaceEmbedding.institute_id == ctx.institute_id,
            FaceEmbedding.is_active == True,
            FaceEmbedding.model_version == validated_version,
            Student.institute_id == ctx.institute_id,
            Student.status == "ACTIVE",
            FaceEmbedding.student_id > after_student_id,
        )
        .order_by(FaceEmbedding.student_id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    next_after = page_rows[-1].student_id if (has_more and page_rows) else None

    items: list[DeviceEmbeddingSnapshotItem] = []
    for row in page_rows:
        try:
            validated_vec = validate_embedding_vector(row.embedding, row.model_version)
        except ValueError as exc:
            logger.warning(
                "Skipping invalid face_embedding id=%s student_id=%s model_version=%s: %s",
                row.id,
                row.student_id,
                row.model_version,
                exc,
            )
            continue
        items.append(
            DeviceEmbeddingSnapshotItem(
                student_id=row.student_id,
                embedding_id=row.id,
                model_version=row.model_version,
                embedding=validated_vec,
                updated_at=row.updated_at,
            )
        )

    return DeviceEmbeddingSnapshotResponse(
        institute_id=ctx.institute_id,
        model_version=validated_version,
        snapshot_cursor=int(snapshot_cursor),
        items=items,
        next_after_student_id=next_after,
        has_more=has_more,
    )


@router.get(
    "/device/embeddings/changes",
    response_model=DeviceEmbeddingChangesResponse,
)
def get_device_embeddings_changes(
    cursor: int = Query(default=0, ge=0),
    model_version: str = Query(default="dlib-128d"),
    limit: int = Query(default=200, ge=1, le=500),
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    validated_version = _validate_model_version(model_version)
    _enforce_sync_rate_limit(ctx.device_id)

    watermark = int(ctx.institute.embedding_retention_watermark or 0)
    if cursor < watermark:
        return DeviceEmbeddingChangesResponse(
            institute_id=ctx.institute_id,
            model_version=validated_version,
            next_cursor=cursor,
            has_more=False,
            resync_required=True,
            watermark=watermark,
            changes=[],
        )

    _acquire_embedding_sync_shared_lock(db, ctx.institute_id)

    change_rows = (
        db.query(EmbeddingSyncChange)
        .filter(
            EmbeddingSyncChange.institute_id == ctx.institute_id,
            EmbeddingSyncChange.model_version == validated_version,
            EmbeddingSyncChange.id > cursor,
        )
        .order_by(EmbeddingSyncChange.id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(change_rows) > limit
    page_changes = change_rows[:limit]

    upsert_student_ids = {
        c.student_id for c in page_changes if c.change_type == "UPSERT"
    }
    active_by_student: dict[int, FaceEmbedding] = {}
    if upsert_student_ids:
        active_rows = (
            db.query(FaceEmbedding)
            .join(
                Student,
                (Student.id == FaceEmbedding.student_id)
                & (Student.institute_id == FaceEmbedding.institute_id),
            )
            .filter(
                FaceEmbedding.institute_id == ctx.institute_id,
                FaceEmbedding.model_version == validated_version,
                FaceEmbedding.is_active == True,
                Student.status == "ACTIVE",
                FaceEmbedding.student_id.in_(upsert_student_ids),
            )
            .all()
        )
        active_by_student = {e.student_id: e for e in active_rows}

    items: list[DeviceEmbeddingChangeItem] = []
    for c in page_changes:
        if c.change_type == "UPSERT":
            emb = active_by_student.get(c.student_id)
            if emb is not None:
                try:
                    validated_vec = validate_embedding_vector(emb.embedding, emb.model_version)
                except ValueError as exc:
                    logger.warning(
                        "Skipping invalid change embedding id=%s student_id=%s model_version=%s: %s",
                        emb.id,
                        c.student_id,
                        emb.model_version,
                        exc,
                    )
                    validated_vec = None
                if validated_vec is not None:
                    items.append(
                        DeviceEmbeddingChangeItem(
                            change_id=c.id,
                            change_type="UPSERT",
                            student_id=c.student_id,
                            model_version=c.model_version,
                            embedding_id=emb.id,
                            embedding=validated_vec,
                            updated_at=emb.updated_at,
                            created_at=c.created_at,
                        )
                    )
                    continue
            else:
                # Underlying embedding or student was subsequently deactivated
                items.append(
                    DeviceEmbeddingChangeItem(
                        change_id=c.id,
                        change_type="DELETE",
                        student_id=c.student_id,
                        model_version=c.model_version,
                        embedding_id=c.embedding_id,
                        embedding=None,
                        updated_at=None,
                        created_at=c.created_at,
                    )
                )
        else:
            items.append(
                DeviceEmbeddingChangeItem(
                    change_id=c.id,
                    change_type="DELETE",
                    student_id=c.student_id,
                    model_version=c.model_version,
                    embedding_id=c.embedding_id,
                    embedding=None,
                    updated_at=None,
                    created_at=c.created_at,
                )
            )

    next_cursor = int(page_changes[-1].id) if page_changes else cursor

    return DeviceEmbeddingChangesResponse(
        institute_id=ctx.institute_id,
        model_version=validated_version,
        next_cursor=next_cursor,
        has_more=has_more,
        resync_required=False,
        watermark=watermark,
        changes=items,
    )


@router.get(
    "/device/students/snapshot",
    response_model=DeviceStudentSnapshotResponse,
)
def get_device_students_snapshot(
    after_student_id: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    snapshot_cursor: Optional[int] = Query(default=None, ge=0),
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    _enforce_sync_rate_limit(ctx.device_id)
    _acquire_student_sync_shared_lock(db, ctx.institute_id)

    if snapshot_cursor is None:
        snapshot_cursor = (
            db.query(func.coalesce(func.max(StudentSyncChange.id), 0))
            .filter(StudentSyncChange.institute_id == ctx.institute_id)
            .scalar()
            or 0
        )

    rows = (
        db.query(Student, Classroom.name, Section.name)
        .join(
            Classroom,
            (Classroom.id == Student.class_id)
            & (Classroom.institute_id == Student.institute_id),
        )
        .join(
            Section,
            (Section.id == Student.section_id)
            & (Section.institute_id == Student.institute_id)
            & (Section.class_id == Student.class_id),
        )
        .filter(
            Student.institute_id == ctx.institute_id,
            Student.status == "ACTIVE",
            Student.id > after_student_id,
        )
        .order_by(Student.id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    next_after = page_rows[-1][0].id if (has_more and page_rows) else None

    items = [
        DeviceStudentSnapshotItem(
            student_id=student.id,
            student_name=student.name,
            roll_number=student.roll_number,
            class_name=class_name,
            section_name=section_name,
            student_status=student.status,
        )
        for student, class_name, section_name in page_rows
    ]

    return DeviceStudentSnapshotResponse(
        institute_id=ctx.institute_id,
        snapshot_cursor=int(snapshot_cursor),
        items=items,
        next_after_student_id=next_after,
        has_more=has_more,
    )


@router.get(
    "/device/students/changes",
    response_model=DeviceStudentChangesResponse,
)
def get_device_students_changes(
    cursor: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    ctx: DeviceContext = Depends(get_device_context),
    db: Session = Depends(get_db),
):
    _enforce_sync_rate_limit(ctx.device_id)

    watermark = int(ctx.institute.student_retention_watermark or 0)
    if cursor < watermark:
        return DeviceStudentChangesResponse(
            institute_id=ctx.institute_id,
            next_cursor=cursor,
            has_more=False,
            resync_required=True,
            watermark=watermark,
            changes=[],
        )

    _acquire_student_sync_shared_lock(db, ctx.institute_id)

    change_rows = (
        db.query(StudentSyncChange)
        .filter(
            StudentSyncChange.institute_id == ctx.institute_id,
            StudentSyncChange.id > cursor,
        )
        .order_by(StudentSyncChange.id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(change_rows) > limit
    page_changes = change_rows[:limit]

    upsert_student_ids = {
        c.student_id for c in page_changes if c.change_type == "UPSERT"
    }
    active_by_student: dict[int, tuple[Student, str, str]] = {}
    if upsert_student_ids:
        active_rows = (
            db.query(Student, Classroom.name, Section.name)
            .join(
                Classroom,
                (Classroom.id == Student.class_id)
                & (Classroom.institute_id == Student.institute_id),
            )
            .join(
                Section,
                (Section.id == Student.section_id)
                & (Section.institute_id == Student.institute_id)
                & (Section.class_id == Student.class_id),
            )
            .filter(
                Student.institute_id == ctx.institute_id,
                Student.status == "ACTIVE",
                Student.id.in_(upsert_student_ids),
            )
            .all()
        )
        active_by_student = {
            student.id: (student, class_name, section_name)
            for student, class_name, section_name in active_rows
        }

    items: list[DeviceStudentChangeItem] = []
    for c in page_changes:
        if c.change_type == "UPSERT":
            active = active_by_student.get(c.student_id)
            if active is not None:
                student, class_name, section_name = active
                items.append(
                    DeviceStudentChangeItem(
                        change_id=c.id,
                        change_type="UPSERT",
                        student_id=c.student_id,
                        student_name=student.name,
                        roll_number=student.roll_number,
                        class_name=class_name,
                        section_name=section_name,
                        student_status=student.status,
                        created_at=c.created_at,
                    )
                )
            else:
                items.append(
                    DeviceStudentChangeItem(
                        change_id=c.id,
                        change_type="DELETE",
                        student_id=c.student_id,
                        created_at=c.created_at,
                    )
                )
        else:
            items.append(
                DeviceStudentChangeItem(
                    change_id=c.id,
                    change_type="DELETE",
                    student_id=c.student_id,
                    created_at=c.created_at,
                )
            )

    next_cursor = int(page_changes[-1].id) if page_changes else cursor

    return DeviceStudentChangesResponse(
        institute_id=ctx.institute_id,
        next_cursor=next_cursor,
        has_more=has_more,
        resync_required=False,
        watermark=watermark,
        changes=items,
    )
