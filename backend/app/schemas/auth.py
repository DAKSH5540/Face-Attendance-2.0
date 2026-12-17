import re
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, field_validator

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _validate_email_format(value: str) -> str:
    cleaned = value.strip().lower()
    if not _EMAIL_RE.match(cleaned):
        raise ValueError("Invalid email address")
    return cleaned


class LoginRequest(BaseModel):
    email: str
    password: str
    institute_id: Optional[int] = None
    institute_slug: Optional[str] = None


class InstituteOption(BaseModel):
    institute_id: int
    name: str
    slug: str
    role: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    scope: str
    institute_id: Optional[int] = None
    role: Optional[str] = None


class InstituteSelectionRequiredResponse(BaseModel):
    requires_institute_selection: bool = True
    selection_token: str
    token_type: str = "bearer"
    institutes: list[InstituteOption]


class SelectInstituteRequest(BaseModel):
    institute_id: int


class MeResponse(BaseModel):
    id: int
    name: str
    email: str
    scope: str
    is_platform_super_admin: bool
    institute_id: Optional[int] = None
    institute_name: Optional[str] = None
    role: Optional[str] = None


class InstituteRegisterAdminInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    email: str
    password: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Administrator name must not be empty")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_format(v)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters long")
        return v


class InstituteRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    slug: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    timezone: str = "Asia/Kolkata"
    admin: InstituteRegisterAdminInput

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Institute name must not be empty")
        return cleaned

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _SLUG_RE.match(cleaned):
            raise ValueError(
                "Slug must contain only lowercase letters, numbers, and single hyphens"
            )
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_format(v)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        cleaned = v.strip()
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone: {v}") from exc
        return cleaned


class InstituteRegisterResponse(BaseModel):
    institute_id: int
    name: str
    slug: str
    status: str
    email_delivery_status: str
    message: str


class VerifyEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str

    @field_validator("token")
    @classmethod
    def validate_token(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Verification token is required")
        return cleaned


class VerifyEmailResponse(BaseModel):
    verified: bool
    message: str


class ResendVerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_format(v)


class ResendVerificationResponse(BaseModel):
    message: str
