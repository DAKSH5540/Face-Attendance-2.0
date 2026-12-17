from datetime import datetime
import re
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.schemas.auth import _validate_email_format
from pydantic import BaseModel, ConfigDict, field_validator

_PHONE_RE = re.compile(r"^[0-9+\-\s()]{7,32}$")


class InstituteProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    timezone: str
    status: str
    approved_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class InstituteProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    timezone: str = "Asia/Kolkata"

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Institute name must not be empty")
        if len(cleaned) > 255:
            raise ValueError("Institute name must not exceed 255 characters")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        cleaned = _validate_email_format(v)
        if len(cleaned) > 255:
            raise ValueError("Email must not exceed 255 characters")
        return cleaned

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not _PHONE_RE.match(cleaned) or sum(ch.isdigit() for ch in cleaned) < 7:
            raise ValueError("Invalid phone number format")
        return cleaned

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if len(cleaned) > 1000:
            raise ValueError("Address must not exceed 1000 characters")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or len(cleaned) > 64:
            raise ValueError("Invalid IANA timezone")
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone: {v}") from exc
        return cleaned
