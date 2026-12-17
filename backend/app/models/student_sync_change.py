from app.database.base import Base
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)

# Mandatory PostgreSQL advisory lock namespace for student metadata mutations and sync snapshots:
# - Writers (create/update/deactivate student + insert change):
#     SELECT pg_advisory_xact_lock(STUDENT_SYNC_LOCK_NAMESPACE, institute_id)
# - Readers (incremental sync and snapshot capture in READ COMMITTED):
#     SELECT pg_advisory_xact_lock_shared(STUDENT_SYNC_LOCK_NAMESPACE, institute_id)
# Note: When acquiring both embedding (1001) and student (1003) locks in one transaction,
# always acquire 1001 first, then 1003, to prevent deadlocks.
STUDENT_SYNC_LOCK_NAMESPACE = 1003


class StudentSyncChange(Base):
    """Persistent UPSERT/DELETE tombstone log for desktop student metadata synchronization.

    Note: student_id intentionally has no foreign key to students.id so DELETE
    tombstones survive student removal and remain deliverable to offline devices.
    """

    __tablename__ = "student_sync_changes"
    __table_args__ = (
        CheckConstraint(
            "change_type IN ('UPSERT', 'DELETE')",
            name="ck_student_sync_changes_type",
        ),
        Index(
            "ix_student_sync_cursor",
            "institute_id",
            "id",
        ),
        Index("ix_student_sync_created_at", "created_at"),
    )

    id = Column(BigInteger, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
    )
    student_id = Column(Integer, nullable=False)
    change_type = Column(String(16), nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
