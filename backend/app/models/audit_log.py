from app.database.base import Base
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB


class AuditLog(Base):
    """Immutable audit trail for platform and tenant-scoped actions."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institute_id", "actor_device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_audit_logs_institute_device",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "actor_device_id IS NULL OR institute_id IS NOT NULL",
            name="ck_audit_logs_device_requires_institute",
        ),
        CheckConstraint(
            "actor_user_id IS NOT NULL OR actor_device_id IS NOT NULL",
            name="ck_audit_logs_actor_present",
        ),
    )

    id = Column(Integer, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    actor_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_device_id = Column(Integer, nullable=True)
    action = Column(String(100), nullable=False, index=True)
    entity_type = Column(String(100), nullable=False)
    entity_id = Column(String(64), nullable=True)
    details = Column("metadata", JSONB, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
