from typing import Optional

from app.core.dependencies import (
    TenantContext,
    get_tenant_context,
    require_roles,
)
from app.database.session import get_db
from app.models.classroom import Classroom
from app.models.section import Section
from app.models.student import Student
from app.schemas.section import SectionCreate, SectionUpdate
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter()


@router.post("/sections", status_code=status.HTTP_201_CREATED)
def create_section(
    payload: SectionCreate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    classroom = (
        db.query(Classroom)
        .filter(
            Classroom.id == payload.class_id,
            Classroom.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not classroom:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Class not found",
        )

    existing = (
        db.query(Section)
        .filter(
            Section.institute_id == ctx.institute_id,
            Section.class_id == payload.class_id,
            func.lower(Section.name) == payload.name.lower(),
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Section with this name already exists in the selected class",
        )

    section = Section(
        institute_id=ctx.institute_id,
        name=payload.name,
        class_id=payload.class_id,
    )

    db.add(section)
    db.commit()
    db.refresh(section)

    return {
        "id": section.id,
        "name": section.name,
        "class_id": section.class_id,
        "institute_id": section.institute_id,
    }


@router.get("/sections")
def get_sections(
    class_id: Optional[int] = Query(default=None),
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    query = db.query(Section).filter(Section.institute_id == ctx.institute_id)

    if class_id is not None:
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
        query = query.filter(Section.class_id == class_id)

    sections = query.order_by(Section.id.asc()).all()

    return sections


@router.put("/sections/{section_id}")
def update_section(
    section_id: int,
    payload: SectionUpdate,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    section = (
        db.query(Section)
        .filter(
            Section.id == section_id,
            Section.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not section:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Section not found",
        )

    target_class = (
        db.query(Classroom)
        .filter(
            Classroom.id == payload.class_id,
            Classroom.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not target_class:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Class not found",
        )

    if payload.class_id != section.class_id:
        assigned_student = (
            db.query(Student.id)
            .filter(
                Student.institute_id == ctx.institute_id,
                Student.section_id == section.id,
            )
            .first()
        )
        if assigned_student is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot reassign section to another class while students are assigned to this section",
            )

    duplicate = (
        db.query(Section)
        .filter(
            Section.institute_id == ctx.institute_id,
            Section.class_id == payload.class_id,
            func.lower(Section.name) == payload.name.lower(),
            Section.id != section_id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Section with this name already exists in the selected class",
        )

    section.name = payload.name
    section.class_id = payload.class_id
    db.commit()
    db.refresh(section)

    return {
        "id": section.id,
        "name": section.name,
        "class_id": section.class_id,
        "institute_id": section.institute_id,
    }
