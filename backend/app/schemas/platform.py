from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, field_validator


class InstituteListItem(BaseModel):
    id: int
    name: str
    slug: str
    email: str
    status: str
    created_at: datetime
    approved_at: Optional[datetime] = None


class InstituteDetailResponse(BaseModel):
    id: int
    name: str
    slug: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    timezone: str
    status: str
    approved_by: Optional[int] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    total_memberships: int
    active_memberships: int


class InstituteReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Reason must not be empty")
        return cleaned


class InstituteStatusChangeResponse(BaseModel):
    id: int
    name: str
    slug: str
    status: str
    approved_by: Optional[int] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    message: str


class PlatformAuditLogItem(BaseModel):
    id: int
    institute_id: Optional[int] = None
    institute_name: Optional[str] = None
    actor_user_id: Optional[int] = None
    actor_user_email: Optional[str] = None
    actor_device_id: Optional[int] = None
    actor_device_identifier: Optional[str] = None
    action: str
    entity_type: str
    entity_id: Optional[str] = None
    details: Optional[dict[str, Any]] = None
    created_at: datetime


class PlatformAuditLogListResponse(BaseModel):
    items: list[PlatformAuditLogItem]
    total: int
    page: int
    limit: int
