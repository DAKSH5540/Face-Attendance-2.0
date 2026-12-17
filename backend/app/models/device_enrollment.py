from app.database.base import Base
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    func,
)


class DeviceEnrollment(Base):
    """Single-use, time-limited enrollment code binding a pending device to an institute."""

    __tablename__ = "device_enrollments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institute_id", "device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_device_enrollments_institute_device",
            ondelete="RESTRICT",
        ),
    )

    id = Column(Integer, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash = Column(String(64), nullable=False, unique=True)
    device_name_hint = Column(String(150), nullable=True)
    created_by = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    device_id = Column(Integer, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
