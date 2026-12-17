from app.database.base import Base
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)


class DeviceAttendanceAck(Base):
    """Durable per-institute/client_event_id acknowledgement ledger for device attendance events.

    Records deterministic terminal outcomes (CREATED, DUPLICATE_EVENT, ALREADY_MARKED_TODAY,
    INVALID_STUDENT, INVALID_TIMESTAMP) along with a canonical SHA-256 payload digest so
    retried batch uploads remain idempotent and payload/device mismatches are rejected.

    Note: student_id intentionally has no foreign key to students.id so INVALID_STUDENT
    acknowledgements can be persisted durably.
    """

    __tablename__ = "device_attendance_acks"
    __table_args__ = (
        UniqueConstraint(
            "institute_id",
            "client_event_id",
            name="uq_device_attendance_acks_institute_client_event",
        ),
        ForeignKeyConstraint(
            ["institute_id", "device_id"],
            ["devices.institute_id", "devices.id"],
            name="fk_device_attendance_acks_institute_device",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "outcome IN ('CREATED', 'DUPLICATE_EVENT', 'ALREADY_MARKED_TODAY', 'INVALID_STUDENT', 'INVALID_TIMESTAMP')",
            name="ck_device_attendance_acks_outcome",
        ),
        Index(
            "ix_device_attendance_acks_institute_ack_at",
            "institute_id",
            "ack_at_utc",
        ),
        Index(
            "ix_device_attendance_acks_device_ack_at",
            "device_id",
            "ack_at_utc",
        ),
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
    )
    device_id = Column(Integer, nullable=False)
    client_event_id = Column(String(128), nullable=False)
    student_id = Column(Integer, nullable=False)
    outcome = Column(String(64), nullable=False)
    attendance_id = Column(
        Integer,
        ForeignKey("attendance.id", ondelete="SET NULL"),
        nullable=True,
    )
    payload_digest = Column(String(64), nullable=False)
    ack_at_utc = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
