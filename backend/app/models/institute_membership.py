from app.database.base import Base
from sqlalchemy import (
    Boolean,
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


class InstituteMembership(Base):
    """Associates a user with an institute and assigns their tenant role."""

    __tablename__ = "institute_memberships"
    __table_args__ = (
        UniqueConstraint(
            "institute_id", "user_id", name="uq_institute_memberships_institute_user"
        ),
        CheckConstraint(
            "role IN ('INSTITUTE_ADMIN', 'TEACHER', 'ATTENDANCE_OPERATOR', 'VIEWER')",
            name="ck_institute_memberships_role",
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    institute_id = Column(
        Integer,
        ForeignKey("institutes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String(32), nullable=False)
    is_active = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
