from app.database.base import Base
from sqlalchemy import Boolean, Column, DateTime, Integer, String, func, text


class User(Base):
    """Platform or institute user account (replaces legacy single-tenant Admin)."""

    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    is_platform_super_admin = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    requires_email_verification = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    email_verified_at = Column(DateTime(timezone=True), nullable=True)
    token_version = Column(
        Integer, nullable=False, default=1, server_default=text("1")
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
