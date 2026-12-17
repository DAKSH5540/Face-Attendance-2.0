from app.database.base import Base
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)


class InstituteInvitation(Base):
    """Hashed, single-use, institute-scoped membership invitation."""

    __tablename__ = "institute_invitations"
    __table_args__ = (
        CheckConstraint(
            "role IN ('INSTITUTE_ADMIN', 'TEACHER', 'ATTENDANCE_OPERATOR', 'VIEWER')",
            name="ck_institute_invitations_role",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'REVOKED', 'EXPIRED')",
            name="ck_institute_invitations_status",
        ),
        Index(
            "uq_institute_invitations_pending_email",
            "institute_id",
            text("lower(invited_email)"),
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
            sqlite_where=text("status = 'PENDING'"),
        ),
    )

    id = Column(Integer, primary_key=True)
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invited_email = Column(String(255), nullable=False)
    role = Column(String(32), nullable=False)
    token_hash = Column(String(128), unique=True, nullable=False)
    status = Column(
        String(32),
        nullable=False,
        default="PENDING",
        server_default=text("'PENDING'"),
    )
    invited_by = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
