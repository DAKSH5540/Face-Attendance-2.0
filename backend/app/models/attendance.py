from app.database.base import Base
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)


class Attendance(Base):

    __tablename__ = "attendance"
    __table_args__ = (
        UniqueConstraint(
            "institute_id",
            "student_id",
            "attendance_date",
            name="uq_attendance_institute_student_date",
        ),
        UniqueConstraint(
            "institute_id",
            "client_event_id",
            name="uq_attendance_institute_client_event",
        ),
        ForeignKeyConstraint(
            ["institute_id", "student_id"],
            ["students.institute_id", "students.id"],
            name="fk_attendance_institute_student",
        ),
        ForeignKeyConstraint(
            ["institute_id", "device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_attendance_institute_device",
        ),
        ForeignKeyConstraint(
            ["institute_id", "marked_by_user_id"],
            ["institute_memberships.institute_id", "institute_memberships.user_id"],
            name="fk_attendance_institute_marked_by",
        ),
        Index("ix_attendance_institute_date", "institute_id", "attendance_date"),
    )

    id = Column(Integer, primary_key=True)

    institute_id = Column(
        Integer, ForeignKey("institutes.id"), nullable=False, index=True
    )

    student_id = Column(Integer, nullable=False)

    device_id = Column(Integer, nullable=True)

    marked_by_user_id = Column(Integer, nullable=True)

    attendance_date = Column(Date, nullable=False)

    check_in_time = Column(DateTime(timezone=True), server_default=func.now())

    status = Column(Boolean, default=True)

    confidence_score = Column(Float, nullable=True)

    client_event_id = Column(String(64), nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
