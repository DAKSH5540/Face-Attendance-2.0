from datetime import datetime
from typing import Literal, Optional, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

DeviceStatus = Literal["PENDING", "ACTIVE", "SUSPENDED", "REVOKED"]


class DeviceEnrollmentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_name_hint: Optional[str] = Field(default=None, max_length=150)
    expires_in_minutes: int = Field(default=15, ge=5, le=60)

    @field_validator("device_name_hint")
    @classmethod
    def validate_hint(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class DeviceEnrollmentCreateResponse(BaseModel):
    id: int
    institute_id: int
    enrollment_code: str
    device_name_hint: Optional[str] = None
    expires_at: datetime


class DeviceEnrollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enrollment_code: str = Field(min_length=1, max_length=255)
    device_identifier: str = Field(min_length=1, max_length=128)
    device_name: str = Field(min_length=1, max_length=150)

    @field_validator("enrollment_code", "device_identifier", "device_name")
    @classmethod
    def validate_non_empty(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Field must not be empty")
        return cleaned


class DeviceEnrollResponse(BaseModel):
    id: int
    institute_id: int
    device_identifier: str
    device_name: str
    status: DeviceStatus


class DeviceActionReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = Field(default=None, max_length=500)


class DeviceSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    institute_id: int
    device_name: str
    device_identifier: str
    status: DeviceStatus
    credential_version: int
    last_seen_at: Optional[datetime] = None
    created_by: Optional[int] = None
    created_at: datetime
    revoked_at: Optional[datetime] = None


class DeviceCredentialResponse(BaseModel):
    device: DeviceSummary
    device_secret: str


class DeviceTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    institute_slug: str = Field(min_length=1, max_length=100)
    device_identifier: str = Field(min_length=1, max_length=128)
    device_secret: str = Field(min_length=1, max_length=255)

    @field_validator("institute_slug", "device_identifier", "device_secret")
    @classmethod
    def validate_required_non_empty(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Field must not be empty")
        return cleaned


class DeviceTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    device_id: int
    institute_id: int


class DeviceMeResponse(BaseModel):
    device_id: int
    institute_id: int
    device_identifier: str
    device_name: str
    status: DeviceStatus
    credential_version: int
    recovery_status: Optional[str] = None
    recovery_generation: Optional[str] = None
    recovery_point_utc: Optional[datetime] = None
    replay_window_until_utc: Optional[datetime] = None
