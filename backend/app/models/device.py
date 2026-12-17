from app.database.base import Base
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)


class Device(Base):
    """Registered desktop recognition terminal bound to a single institute."""

    __tablename__ = "devices"
    __table_args__ = (
        UniqueConstraint("institute_id", "id", name="uq_devices_institute_id_id"),
        UniqueConstraint(
            "institute_id", "device_identifier", name="uq_devices_institute_identifier"
        ),
        CheckConstraint(
            "status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REVOKED')",
            name="ck_devices_status",
        ),
        CheckConstraint(
            "status NOT IN ('ACTIVE', 'SUSPENDED') OR credential_hash IS NOT NULL",
            name="ck_devices_active_credential",
        ),
    )

    id = Column(Integer, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    device_name = Column(String(150), nullable=False)
    device_identifier = Column(String(128), nullable=False)
    credential_hash = Column(String(255), nullable=True)
    credential_version = Column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    status = Column(
        String(32),
        nullable=False,
        default="PENDING",
        server_default=text("'PENDING'"),
    )
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_by = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at = Column(DateTime(timezone=True), nullable=True)
