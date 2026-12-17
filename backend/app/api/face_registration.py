import io
import os
from pathlib import Path
import tempfile
import warnings

from app.core.config import ENROLLMENT_IMAGES_DIR
from app.core.dependencies import (
    TenantContext,
    get_tenant_context,
    require_roles,
)
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.embedding_sync_change import (
    EMBEDDING_SYNC_LOCK_NAMESPACE,
    EmbeddingSyncChange,
)
from app.models.face_embedding import FaceEmbedding
from app.models.student import Student
from app.schemas.face_embedding import (
    FaceRegistrationCreate,
    validate_embedding_vector,
)
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import text
from sqlalchemy.orm import Session

router = APIRouter()

_MAX_PHOTO_BYTES = 2 * 1024 * 1024  # 2 MB
_MAX_PHOTO_DIMENSION = 4096
_STORED_PHOTO_MAX_DIMENSION = 1024


def _acquire_embedding_sync_lock(db: Session, institute_id: int) -> None:
    """Acquire per-institute PostgreSQL transaction advisory lock for embedding mutations."""
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :inst_id)"),
            {"ns": EMBEDDING_SYNC_LOCK_NAMESPACE, "inst_id": institute_id},
        )


def _get_institute_student_or_404(
    db: Session, institute_id: int, student_id: int
) -> Student:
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


@router.post("/face/register")
def register_face(
    payload: FaceRegistrationCreate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    try:
        validated_embedding = validate_embedding_vector(
            payload.embedding, payload.model_version
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        _acquire_embedding_sync_lock(db, ctx.institute_id)
        _get_institute_student_or_404(db, ctx.institute_id, payload.student_id)

        existing_embedding = (
            db.query(FaceEmbedding)
            .filter(
                FaceEmbedding.student_id == payload.student_id,
                FaceEmbedding.institute_id == ctx.institute_id,
                FaceEmbedding.is_active == True,
            )
            .first()
        )
        if existing_embedding:
            raise HTTPException(status_code=400, detail="Face already registered")

        face_embedding = FaceEmbedding(
            institute_id=ctx.institute_id,
            student_id=payload.student_id,
            embedding=validated_embedding,
            model_version=payload.model_version,
            image_count=payload.image_count,
            is_active=True,
        )
        db.add(face_embedding)
        db.flush()

        db.add(
            EmbeddingSyncChange(
                institute_id=ctx.institute_id,
                student_id=payload.student_id,
                change_type="UPSERT",
                model_version=face_embedding.model_version,
                embedding_id=face_embedding.id,
            )
        )
        db.commit()
        db.refresh(face_embedding)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    return {"message": "Face registered successfully"}


@router.get("/face/student/{student_id}")
def get_face_status(
    student_id: int,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    _get_institute_student_or_404(db, ctx.institute_id, student_id)

    embedding = (
        db.query(FaceEmbedding)
        .filter(
            FaceEmbedding.student_id == student_id,
            FaceEmbedding.institute_id == ctx.institute_id,
            FaceEmbedding.is_active == True,
        )
        .first()
    )

    return {"student_id": student_id, "registered": embedding is not None}


@router.put("/face/student/{student_id}")
def update_face_registration(
    student_id: int,
    payload: FaceRegistrationCreate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    try:
        validated_embedding = validate_embedding_vector(
            payload.embedding, payload.model_version
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        _acquire_embedding_sync_lock(db, ctx.institute_id)
        _get_institute_student_or_404(db, ctx.institute_id, student_id)

        existing_embedding = (
            db.query(FaceEmbedding)
            .filter(
                FaceEmbedding.student_id == student_id,
                FaceEmbedding.institute_id == ctx.institute_id,
                FaceEmbedding.is_active == True,
            )
            .first()
        )
        if existing_embedding:
            existing_embedding.is_active = False

        new_embedding = FaceEmbedding(
            institute_id=ctx.institute_id,
            student_id=student_id,
            embedding=validated_embedding,
            model_version=payload.model_version,
            image_count=payload.image_count,
            is_active=True,
        )
        db.add(new_embedding)
        db.flush()

        db.add(
            EmbeddingSyncChange(
                institute_id=ctx.institute_id,
                student_id=student_id,
                change_type="UPSERT",
                model_version=new_embedding.model_version,
                embedding_id=new_embedding.id,
            )
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    return {"message": "Face re-registered successfully"}


def _restrict_posix_mode(path: Path, mode: int) -> None:
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _validate_and_reencode_jpeg(raw_bytes: bytes) -> bytes:
    """Decode uploaded image bytes, validate dimensions, and re-encode as clean JPEG without EXIF."""
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded photograph is empty",
        )
    if len(raw_bytes) > _MAX_PHOTO_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Enrollment photograph exceeds maximum size of 2 MB",
        )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as img:
                width, height = img.size
                if (
                    width <= 0
                    or height <= 0
                    or width > _MAX_PHOTO_DIMENSION
                    or height > _MAX_PHOTO_DIMENSION
                    or (width * height) > (_MAX_PHOTO_DIMENSION * _MAX_PHOTO_DIMENSION)
                ):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Enrollment photograph dimensions exceed allowed limits",
                    )
                img.load()
                normalized = ImageOps.exif_transpose(img).convert("RGB")
                normalized.thumbnail(
                    (_STORED_PHOTO_MAX_DIMENSION, _STORED_PHOTO_MAX_DIMENSION),
                    Image.Resampling.LANCZOS,
                )
                out_buf = io.BytesIO()
                normalized.save(out_buf, format="JPEG", quality=85, optimize=True)
                return out_buf.getvalue()
    except HTTPException:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        OSError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid or corrupted enrollment photograph",
        ) from exc


@router.post("/face/student/{student_id}/photo")
async def upload_face_photo(
    student_id: int,
    response: Response,
    file: UploadFile = File(...),
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    student = _get_institute_student_or_404(db, ctx.institute_id, student_id)
    if student.id <= 0:
        raise HTTPException(status_code=400, detail="Invalid student ID")

    raw_bytes = await file.read(_MAX_PHOTO_BYTES + 1)
    clean_jpeg = _validate_and_reencode_jpeg(raw_bytes)

    base_root = Path(
        os.getenv("ENROLLMENT_IMAGES_DIR", str(ENROLLMENT_IMAGES_DIR))
    ).resolve()
    base_root.mkdir(parents=True, exist_ok=True)
    _restrict_posix_mode(base_root, 0o700)

    student_dir = (base_root / f"student_{student.id}").resolve()
    try:
        student_dir.relative_to(base_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid student photo directory") from exc

    student_dir.mkdir(parents=True, exist_ok=True)
    _restrict_posix_mode(student_dir, 0o700)

    target_path = (student_dir / "image_1.jpg").resolve()
    try:
        target_path.relative_to(student_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid target photo path") from exc

    fd, tmp_name = tempfile.mkstemp(
        prefix=".image_1_", suffix=".tmp", dir=str(student_dir)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(clean_jpeg)
            fp.flush()
            os.fsync(fp.fileno())
        _restrict_posix_mode(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
        _restrict_posix_mode(target_path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    db.add(
        AuditLog(
            institute_id=ctx.institute_id,
            actor_user_id=ctx.user.id,
            action="STUDENT_FACE_PHOTO_UPLOADED",
            entity_type="student",
            entity_id=str(student.id),
            details={"photo_name": "image_1.jpg", "bytes": len(clean_jpeg)},
        )
    )
    db.commit()

    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return {
        "message": "Enrollment photograph uploaded successfully",
        "student_id": student.id,
    }
