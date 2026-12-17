import re
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MembershipRoleLiteral = Literal[
    "INSTITUTE_ADMIN",
    "TEACHER",
    "ATTENDANCE_OPERATOR",
    "VIEWER",
]


class MembershipItemResponse(BaseModel):
    id: int
    user_id: int
    name: str
    email: str
    role: str
    is_active: bool
    created_at: datetime


class MembershipCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    role: MembershipRoleLiteral

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _EMAIL_RE.match(cleaned):
            raise ValueError("Invalid email address")
        return cleaned


class MembershipUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Optional[MembershipRoleLiteral] = None
    is_active: Optional[bool] = None


class MembershipActionResponse(BaseModel):
    id: int
    user_id: int
    institute_id: int
    role: str
    is_active: bool
    message: str


class InvitationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    role: MembershipRoleLiteral

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _EMAIL_RE.match(cleaned):
            raise ValueError("Invalid email address")
        return cleaned


class InvitationSummaryResponse(BaseModel):
    id: int
    institute_id: int
    invited_email: str
    role: str
    status: str
    invited_by: Optional[int] = None
    expires_at: datetime
    accepted_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    created_at: datetime
    message: Optional[str] = None


class InvitationAcceptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str

    @field_validator("token")
    @classmethod
    def validate_token(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Invitation token is required")
        return cleaned
