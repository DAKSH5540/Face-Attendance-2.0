from datetime import datetime, timezone

from app.database.base import Base
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    text,
)


class FaceEmbedding(Base):

    __tablename__ = "face_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institute_id", "student_id"],
            ["students.institute_id", "students.id"],
            name="fk_face_embeddings_institute_student",
        ),
        Index(
            "uq_face_embeddings_active_student",
            "institute_id",
            "student_id",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
        Index("ix_face_embeddings_active", "institute_id", "is_active"),
    )

    id = Column(Integer, primary_key=True)

    institute_id = Column(
        Integer, ForeignKey("institutes.id"), nullable=False, index=True
    )

    student_id = Column(Integer, nullable=False)

    embedding = Column(Text, nullable=False)

    model_version = Column(String(64), nullable=False)

    image_count = Column(Integer, default=5)

    is_active = Column(Boolean, default=True)

    created_at = Column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
