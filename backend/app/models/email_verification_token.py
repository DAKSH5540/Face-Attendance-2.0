from app.database.base import Base
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func


class EmailVerificationToken(Base):
    """Single-use, hashed email verification token for newly registered users."""

    __tablename__ = "email_verification_tokens"
    __table_args__ = (
        Index(
            "ix_email_verification_tokens_user_active",
            "user_id",
            "used_at",
            "expires_at",
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash = Column(String(128), unique=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
