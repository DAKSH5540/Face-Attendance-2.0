from app.core.dependencies import (
    TenantContext,
    get_tenant_context,
    require_roles,
)
from app.database.session import get_db
from app.models.classroom import Classroom
from app.schemas.classroom import ClassroomCreate, ClassroomUpdate
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter()


@router.post("/classes", status_code=status.HTTP_201_CREATED)
def create_class(
    payload: ClassroomCreate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    existing = (
        db.query(Classroom)
        .filter(
            Classroom.institute_id == ctx.institute_id,
            func.lower(Classroom.name) == payload.name.lower(),
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Class with this name already exists in this institute",
        )

    classroom = Classroom(institute_id=ctx.institute_id, name=payload.name)

    db.add(classroom)
    db.commit()
    db.refresh(classroom)

    return {
        "id": classroom.id,
        "name": classroom.name,
        "institute_id": classroom.institute_id,
    }


@router.get("/classes")
def get_classes(
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    classes = (
        db.query(Classroom)
        .filter(Classroom.institute_id == ctx.institute_id)
        .order_by(Classroom.id.asc())
        .all()
    )

    return classes


@router.put("/classes/{class_id}")
def update_class(
    class_id: int,
    payload: ClassroomUpdate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    classroom = (
        db.query(Classroom)
        .filter(
            Classroom.id == class_id,
            Classroom.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not classroom:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Class not found",
        )

    duplicate = (
        db.query(Classroom)
        .filter(
            Classroom.institute_id == ctx.institute_id,
            func.lower(Classroom.name) == payload.name.lower(),
            Classroom.id != class_id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Class with this name already exists in this institute",
        )

    classroom.name = payload.name
    db.commit()
    db.refresh(classroom)

    return {
        "id": classroom.id,
        "name": classroom.name,
        "institute_id": classroom.institute_id,
    }
