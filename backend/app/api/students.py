import csv
import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.config import ENROLLMENT_IMAGES_DIR

from app.core.dependencies import (
    TenantContext,
    get_tenant_context,
    require_roles,
)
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
from app.schemas.student import (
    StudentCreate,
    StudentImportCommitResponse,
    StudentImportPreviewResponse,
    StudentImportRowResult,
    StudentUpdate,
)
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import exists, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

router = APIRouter()

_MAX_CSV_BYTES = 2 * 1024 * 1024  # 2 MB
_MAX_CSV_ROWS = 5000
_REQUIRED_IMPORT_HEADERS = ("name", "roll_number", "class", "section")
_TEMPLATE_CSV = (
    "name,roll_number,class,section,parent_name,parent_phone\n"
    "Aarav Sharma,10A-001,Class 10,A,Rakesh Sharma,+919876543210\n"
)


@dataclass
class _EvaluatedImportRow:
    result: StudentImportRowResult
    class_id: Optional[int] = None
    section_id: Optional[int] = None


def _validate_class_and_section(
    db: Session, institute_id: int, class_id: int, section_id: int
) -> None:
    """Ensure class and section exist in the tenant institute and section belongs to class."""
    classroom = (
        db.query(Classroom)
        .filter(
            Classroom.id == class_id,
            Classroom.institute_id == institute_id,
        )
        .first()
    )
    if not classroom:
        raise HTTPException(status_code=404, detail="Class not found")

    section = (
        db.query(Section)
        .filter(
            Section.id == section_id,
            Section.institute_id == institute_id,
        )
        .first()
    )
    if not section:
        raise HTTPException(status_code=404, detail="Section not found")

    if section.class_id != class_id:
        raise HTTPException(
            status_code=400, detail="Section does not belong to selected class"
        )


def _get_student_or_404(db: Session, institute_id: int, student_id: int) -> Student:
    student = (
        db.query(Student)
        .filter(
            Student.id == student_id,
            Student.institute_id == institute_id,
        )
        .first()
    )
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
    return student


_ACTIVE_FACE_MODEL_VERSION = "dlib-128d"
_REPRESENTATIVE_PHOTO_NAMES = (
    "image_1.jpg",
    "image_2.jpg",
    "image_3.jpg",
    "image_4.jpg",
    "image_5.jpg",
    "image_1.jpeg",
    "image_1.png",
)


def _resolve_student_face_photo(
    student_id: int, root_dir: Optional[Path] = None
) -> Optional[Path]:
    """Return the deterministic representative enrollment photo path if safely inside root_dir."""
    if student_id <= 0:
        return None
    base_root = (root_dir or Path(os.getenv("ENROLLMENT_IMAGES_DIR", str(ENROLLMENT_IMAGES_DIR)))).resolve()
    student_dir = (base_root / f"student_{student_id}").resolve()
    try:
        student_dir.relative_to(base_root)
    except ValueError:
        return None
    if not student_dir.is_dir():
        return None

    for filename in _REPRESENTATIVE_PHOTO_NAMES:
        candidate = (student_dir / filename).resolve()
        try:
            candidate.relative_to(student_dir)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def _compute_face_status_map(
    db: Session, institute_id: int, student_ids: Optional[list[int]] = None
) -> dict[int, dict]:
    """Compute per-student face registration status without loading embedding vectors."""
    if student_ids is not None and not student_ids:
        return {}

    query = db.query(
        FaceEmbedding.student_id,
        FaceEmbedding.is_active,
        FaceEmbedding.model_version,
        FaceEmbedding.image_count,
        FaceEmbedding.created_at,
        FaceEmbedding.updated_at,
    ).filter(FaceEmbedding.institute_id == institute_id)

    if student_ids is not None:
        query = query.filter(FaceEmbedding.student_id.in_(student_ids))

    rows_by_student: dict[int, list] = {}
    for row in query.all():
        rows_by_student.setdefault(row.student_id, []).append(row)

    status_map: dict[int, dict] = {}
    for sid, rows in rows_by_student.items():
        active_row = next((r for r in rows if r.is_active), None)
        if active_row is not None and active_row.model_version == _ACTIVE_FACE_MODEL_VERSION:
            status_map[sid] = {
                "face_registered": True,
                "face_registration_status": "REGISTERED",
                "face_model_version": active_row.model_version,
                "face_image_count": active_row.image_count,
                "face_registered_at": active_row.updated_at or active_row.created_at,
            }
        else:
            ref_row = active_row or max(
                rows, key=lambda r: (r.updated_at or r.created_at, 0)
            )
            status_map[sid] = {
                "face_registered": False,
                "face_registration_status": "RE_REGISTRATION_REQUIRED",
                "face_model_version": ref_row.model_version,
                "face_image_count": ref_row.image_count,
                "face_registered_at": ref_row.updated_at or ref_row.created_at,
            }

    return status_map


def _serialize_student_with_face_status(student: Student, face_info: Optional[dict]) -> dict:
    info = face_info or {
        "face_registered": False,
        "face_registration_status": "NOT_REGISTERED",
        "face_model_version": None,
        "face_image_count": None,
        "face_registered_at": None,
    }
    return {
        "id": student.id,
        "institute_id": student.institute_id,
        "roll_number": student.roll_number,
        "name": student.name,
        "class_id": student.class_id,
        "section_id": student.section_id,
        "parent_name": student.parent_name,
        "parent_phone": student.parent_phone,
        "status": student.status,
        "has_face_photo": _resolve_student_face_photo(student.id) is not None,
        **info,
    }


@router.post("/students", status_code=status.HTTP_201_CREATED)
def create_student(
    payload: StudentCreate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    _validate_class_and_section(
        db, ctx.institute_id, payload.class_id, payload.section_id
    )

    existing_student = (
        db.query(Student)
        .filter(
            Student.institute_id == ctx.institute_id,
            Student.roll_number == payload.roll_number,
        )
        .first()
    )
    if existing_student:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Roll number already exists in this institute",
        )

    student = Student(
        institute_id=ctx.institute_id,
        roll_number=payload.roll_number,
        name=payload.name,
        class_id=payload.class_id,
        section_id=payload.section_id,
        parent_name=payload.parent_name,
        parent_phone=payload.parent_phone,
    )

    try:
        _acquire_student_sync_lock(db, ctx.institute_id)
        db.add(student)
        db.flush()
        db.add(
            StudentSyncChange(
                institute_id=ctx.institute_id,
                student_id=student.id,
                change_type="UPSERT",
            )
        )
        db.commit()
        db.refresh(student)
    except Exception:
        db.rollback()
        raise

    return student


@router.get("/students")
def get_students(
    search: Optional[str] = Query(default=None),
    class_id: Optional[int] = Query(default=None),
    section_id: Optional[int] = Query(default=None),
    face_status: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=100),
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    query = db.query(Student).filter(Student.institute_id == ctx.institute_id)

    if class_id is not None:
        query = query.filter(Student.class_id == class_id)
    if section_id is not None:
        query = query.filter(Student.section_id == section_id)
    if search:
        query = query.filter(
            or_(
                Student.name.ilike(f"%{search}%"),
                Student.roll_number.ilike(f"%{search}%"),
            )
        )

    if face_status is not None:
        normalized_status = face_status.strip().upper()
        if normalized_status not in (
            "REGISTERED",
            "NOT_REGISTERED",
            "RE_REGISTRATION_REQUIRED",
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid face_status filter",
            )
        has_active_dlib = exists().where(
            FaceEmbedding.institute_id == ctx.institute_id,
            FaceEmbedding.student_id == Student.id,
            FaceEmbedding.is_active == True,
            FaceEmbedding.model_version == _ACTIVE_FACE_MODEL_VERSION,
        )
        has_any_embedding = exists().where(
            FaceEmbedding.institute_id == ctx.institute_id,
            FaceEmbedding.student_id == Student.id,
        )
        if normalized_status == "REGISTERED":
            query = query.filter(has_active_dlib)
        elif normalized_status == "RE_REGISTRATION_REQUIRED":
            query = query.filter(~has_active_dlib, has_any_embedding)
        else:
            query = query.filter(~has_any_embedding)

    offset = (page - 1) * limit
    students = query.order_by(Student.id.asc()).offset(offset).limit(limit).all()
    face_map = _compute_face_status_map(
        db, ctx.institute_id, [s.id for s in students]
    )
    return [
        _serialize_student_with_face_status(s, face_map.get(s.id))
        for s in students
    ]


@router.get("/students/face-status/summary")
def get_students_face_status_summary(
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    student_ids = [
        row[0]
        for row in db.query(Student.id)
        .filter(Student.institute_id == ctx.institute_id)
        .all()
    ]
    face_map = _compute_face_status_map(db, ctx.institute_id, student_ids)
    registered_count = sum(
        1
        for sid in student_ids
        if face_map.get(sid, {}).get("face_registration_status") == "REGISTERED"
    )
    re_registration_required_count = sum(
        1
        for sid in student_ids
        if face_map.get(sid, {}).get("face_registration_status")
        == "RE_REGISTRATION_REQUIRED"
    )
    not_registered_count = (
        len(student_ids) - registered_count - re_registration_required_count
    )
    return {
        "total_students": len(student_ids),
        "registered_count": registered_count,
        "not_registered_count": not_registered_count,
        "re_registration_required_count": re_registration_required_count,
    }


@router.get("/students/{student_id}")
def get_student(
    student_id: int,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    student = _get_student_or_404(db, ctx.institute_id, student_id)
    face_map = _compute_face_status_map(db, ctx.institute_id, [student.id])
    return _serialize_student_with_face_status(student, face_map.get(student.id))


@router.get("/students/{student_id}/face-photo")
def get_student_face_photo(
    student_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    student = _get_student_or_404(db, ctx.institute_id, student_id)
    photo_path = _resolve_student_face_photo(student.id)
    if photo_path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment photograph not found",
        )

    media_type = "image/png" if photo_path.suffix.lower() == ".png" else "image/jpeg"
    data = photo_path.read_bytes()

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="STUDENT_FACE_PHOTO_VIEWED",
            entity_type="student",
            entity_id=str(student.id),
            details={"photo_name": photo_path.name},
        )
    )
    db.commit()

    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Cache-Control": "private, no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.put("/students/{student_id}")
def update_student(
    student_id: int,
    payload: StudentUpdate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    student = _get_student_or_404(db, ctx.institute_id, student_id)

    _validate_class_and_section(
        db, ctx.institute_id, payload.class_id, payload.section_id
    )

    duplicate = (
        db.query(Student)
        .filter(
            Student.institute_id == ctx.institute_id,
            Student.roll_number == payload.roll_number,
            Student.id != student_id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Roll number already exists in this institute",
        )

    try:
        _acquire_student_sync_lock(db, ctx.institute_id)
        student.roll_number = payload.roll_number
        student.name = payload.name
        student.class_id = payload.class_id
        student.section_id = payload.section_id
        student.parent_name = payload.parent_name
        student.parent_phone = payload.parent_phone
        db.add(
            StudentSyncChange(
                institute_id=ctx.institute_id,
                student_id=student.id,
                change_type="UPSERT" if student.status == "ACTIVE" else "DELETE",
            )
        )
        db.commit()
        db.refresh(student)
    except Exception:
        db.rollback()
        raise

    return student


def _acquire_embedding_sync_lock(db: Session, institute_id: int) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :institute_id)"),
            {"ns": EMBEDDING_SYNC_LOCK_NAMESPACE, "institute_id": institute_id},
        )


def _acquire_student_sync_lock(db: Session, institute_id: int) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :institute_id)"),
            {"ns": STUDENT_SYNC_LOCK_NAMESPACE, "institute_id": institute_id},
        )


@router.delete("/students/{student_id}")
def delete_student(
    student_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    student = _get_student_or_404(db, ctx.institute_id, student_id)

    try:
        # Always acquire 1001 before 1003 to prevent lock-order inversion deadlocks.
        _acquire_embedding_sync_lock(db, ctx.institute_id)
        _acquire_student_sync_lock(db, ctx.institute_id)

        active_embeddings = (
            db.query(FaceEmbedding)
            .filter(
                FaceEmbedding.institute_id == ctx.institute_id,
                FaceEmbedding.student_id == student.id,
                FaceEmbedding.is_active == True,
            )
            .all()
        )
        seen_versions: set[str] = set()
        for emb in active_embeddings:
            emb.is_active = False
            if emb.model_version not in seen_versions:
                seen_versions.add(emb.model_version)
                db.add(
                    EmbeddingSyncChange(
                        institute_id=ctx.institute_id,
                        student_id=student.id,
                        change_type="DELETE",
                        model_version=emb.model_version,
                        embedding_id=emb.id,
                    )
                )

        db.add(
            StudentSyncChange(
                institute_id=ctx.institute_id,
                student_id=student.id,
                change_type="DELETE",
            )
        )
        student.status = "INACTIVE"
        db.add(
            AuditLog(
                institute_id=ctx.institute_id,
                actor_user_id=ctx.user.id,
                action="STUDENT_DEACTIVATED",
                entity_type="student",
                entity_id=str(student.id),
                details={"deactivated_model_versions": sorted(seen_versions)},
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {"message": "Student deactivated successfully"}


async def _read_and_evaluate_student_csv(
    file: UploadFile,
    db: Session,
    institute_id: int,
) -> list[_EvaluatedImportRow]:
    """Parse and validate a student CSV upload scoped strictly to the tenant institute."""
    raw_bytes = await file.read(_MAX_CSV_BYTES + 1)
    if len(raw_bytes) > _MAX_CSV_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV file exceeds maximum allowed size of 2 MB",
        )
    if not raw_bytes.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV file is empty",
        )

    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV file must be UTF-8 encoded",
        ) from exc

    reader = csv.DictReader(io.StringIO(decoded))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV header row is missing",
        )

    normalized_headers = [h.strip().lower() for h in reader.fieldnames if h is not None]
    reader.fieldnames = [h.strip().lower() if h is not None else "" for h in reader.fieldnames]
    missing_headers = [h for h in _REQUIRED_IMPORT_HEADERS if h not in normalized_headers]
    if missing_headers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required CSV column(s): {', '.join(missing_headers)}",
        )

    classes = (
        db.query(Classroom)
        .filter(Classroom.institute_id == institute_id)
        .all()
    )
    sections = (
        db.query(Section)
        .filter(Section.institute_id == institute_id)
        .all()
    )
    existing_rolls = {
        row[0]
        for row in db.query(Student.roll_number)
        .filter(Student.institute_id == institute_id)
        .all()
    }

    class_by_name = {c.name.strip().lower(): c for c in classes}
    section_by_class_and_name = {
        (s.class_id, s.name.strip().lower()): s for s in sections
    }

    evaluated: list[_EvaluatedImportRow] = []
    seen_rolls_in_csv: set[str] = set()

    for idx, raw_row in enumerate(reader, start=2):
        if len(evaluated) >= _MAX_CSV_ROWS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"CSV exceeds maximum of {_MAX_CSV_ROWS} rows per import",
            )

        name = (raw_row.get("name") or "").strip()
        roll_number = (raw_row.get("roll_number") or "").strip()
        class_name = (raw_row.get("class") or "").strip()
        section_name = (raw_row.get("section") or "").strip()
        parent_name = (raw_row.get("parent_name") or "").strip() or None
        parent_phone = (raw_row.get("parent_phone") or "").strip() or None

        # Skip completely blank trailing lines
        if not any([name, roll_number, class_name, section_name, parent_name, parent_phone]):
            continue

        errors: list[str] = []
        is_duplicate = False

        if not name:
            errors.append("Student name is required")
        if not roll_number:
            errors.append("Roll number is required")
        if not class_name:
            errors.append("Class is required")
        if not section_name:
            errors.append("Section is required")

        classroom = class_by_name.get(class_name.lower()) if class_name else None
        if class_name and classroom is None:
            errors.append(f"Class '{class_name}' does not exist in this institute")

        section = None
        if classroom is not None and section_name:
            section = section_by_class_and_name.get((classroom.id, section_name.lower()))
            if section is None:
                errors.append(
                    f"Section '{section_name}' does not belong to class '{classroom.name}'"
                )

        if roll_number:
            if roll_number in existing_rolls:
                errors.append(f"Roll number '{roll_number}' already exists in this institute")
                is_duplicate = True
            elif roll_number in seen_rolls_in_csv:
                errors.append(f"Duplicate roll number '{roll_number}' in CSV file")
                is_duplicate = True

        if errors:
            row_status = "SKIPPED" if is_duplicate and len(errors) == 1 else "INVALID"
            evaluated.append(
                _EvaluatedImportRow(
                    result=StudentImportRowResult(
                        row_number=idx,
                        name=name,
                        roll_number=roll_number,
                        class_name=class_name,
                        section_name=section_name,
                        parent_name=parent_name,
                        parent_phone=parent_phone,
                        status=row_status,
                        errors=errors,
                    )
                )
            )
            continue

        seen_rolls_in_csv.add(roll_number)
        assert classroom is not None and section is not None
        evaluated.append(
            _EvaluatedImportRow(
                result=StudentImportRowResult(
                    row_number=idx,
                    name=name,
                    roll_number=roll_number,
                    class_name=classroom.name,
                    section_name=section.name,
                    parent_name=parent_name,
                    parent_phone=parent_phone,
                    status="VALID",
                    errors=[],
                ),
                class_id=classroom.id,
                section_id=section.id,
            )
        )

    return evaluated


@router.get("/students/import/template")
def download_student_import_template(
    _ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
):
    return Response(
        content=_TEMPLATE_CSV,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="students_import_template.csv"'
        },
    )


@router.post("/students/import/preview", response_model=StudentImportPreviewResponse)
async def preview_student_import(
    file: UploadFile = File(...),
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    evaluated = await _read_and_evaluate_student_csv(file, db, ctx.institute_id)
    rows = [item.result for item in evaluated]
    valid_count = sum(1 for r in rows if r.status == "VALID")
    skipped_count = sum(1 for r in rows if r.status == "SKIPPED")
    failed_count = sum(1 for r in rows if r.status == "INVALID")
    return StudentImportPreviewResponse(
        total_rows=len(rows),
        valid_count=valid_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        rows=rows,
    )


@router.post("/students/import", response_model=StudentImportCommitResponse)
async def import_students_csv(
    file: UploadFile = File(...),
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    evaluated = await _read_and_evaluate_student_csv(file, db, ctx.institute_id)
    valid_items = [item for item in evaluated if item.result.status == "VALID"]

    if valid_items:
        try:
            _acquire_student_sync_lock(db, ctx.institute_id)
            created_students: list[tuple[_EvaluatedImportRow, Student]] = []
            for item in valid_items:
                assert item.class_id is not None and item.section_id is not None
                student = Student(
                    institute_id=ctx.institute_id,
                    roll_number=item.result.roll_number,
                    name=item.result.name,
                    class_id=item.class_id,
                    section_id=item.section_id,
                    parent_name=item.result.parent_name,
                    parent_phone=item.result.parent_phone,
                )
                db.add(student)
                created_students.append((item, student))

            db.flush()

            for item, student in created_students:
                db.add(
                    StudentSyncChange(
                        institute_id=ctx.institute_id,
                        student_id=student.id,
                        change_type="UPSERT",
                    )
                )
                item.result.status = "CREATED"

            db.add(
                AuditLog(
                    institute_id=ctx.institute_id,
                    actor_user_id=ctx.user.id,
                    action="STUDENTS_BULK_IMPORTED",
                    entity_type="student",
                    entity_id=str(ctx.institute_id),
                    details={
                        "total_rows": len(evaluated),
                        "created_count": len(created_students),
                        "skipped_count": sum(
                            1 for i in evaluated if i.result.status == "SKIPPED"
                        ),
                        "failed_count": sum(
                            1 for i in evaluated if i.result.status == "INVALID"
                        ),
                    },
                )
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="One or more roll numbers already exist in this institute",
            ) from exc
        except Exception:
            db.rollback()
            raise

    rows = [item.result for item in evaluated]
    return StudentImportCommitResponse(
        total_rows=len(rows),
        created_count=sum(1 for r in rows if r.status == "CREATED"),
        skipped_count=sum(1 for r in rows if r.status == "SKIPPED"),
        failed_count=sum(1 for r in rows if r.status == "INVALID"),
        rows=rows,
    )
