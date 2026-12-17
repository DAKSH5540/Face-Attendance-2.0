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

# Mandatory PostgreSQL advisory lock namespace for embedding mutations and sync snapshots:
# - Writers (register/update/delete embedding + insert tombstone):
#     SELECT pg_advisory_xact_lock(EMBEDDING_SYNC_LOCK_NAMESPACE, institute_id)
# - Readers (incremental sync and snapshot capture in READ COMMITTED):
#     SELECT pg_advisory_xact_lock_shared(EMBEDDING_SYNC_LOCK_NAMESPACE, institute_id)
EMBEDDING_SYNC_LOCK_NAMESPACE = 1001


class EmbeddingSyncChange(Base):
    """Persistent UPSERT/DELETE tombstone log for desktop embedding synchronization.

    Note: student_id intentionally has no foreign key to students.id so DELETE
    tombstones survive student removal and remain deliverable to offline devices.
    """

    __tablename__ = "embedding_sync_changes"
    __table_args__ = (
        CheckConstraint(
            "change_type IN ('UPSERT', 'DELETE')",
            name="ck_embedding_sync_changes_type",
        ),
        Index(
            "ix_embedding_sync_cursor",
            "institute_id",
            "model_version",
            "id",
        ),
        Index("ix_embedding_sync_created_at", "created_at"),
    )

    id = Column(BigInteger, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
    )
    student_id = Column(Integer, nullable=False)
    change_type = Column(String(16), nullable=False)
    model_version = Column(String(64), nullable=False)
    embedding_id = Column(Integer, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
