from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

DeviceAttendanceOutcome = Literal[
    "CREATED",
    "DUPLICATE_EVENT",
    "EVENT_ID_PAYLOAD_MISMATCH",
    "ALREADY_MARKED_TODAY",
    "INVALID_STUDENT",
    "INVALID_TIMESTAMP",
]


class DeviceAttendanceEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_event_id: str = Field(min_length=1, max_length=64)
    student_id: int = Field(gt=0)
    device_event_time: datetime
    confidence_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)

    @field_validator("client_event_id")
    @classmethod
    def validate_client_event_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("client_event_id must not be empty")
        return cleaned


class DeviceAttendanceBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[DeviceAttendanceEventInput] = Field(min_length=1, max_length=100)


class DeviceAttendanceEventResult(BaseModel):
    client_event_id: str
    student_id: int
    success: bool
    outcome: DeviceAttendanceOutcome
    message: str
    attendance_id: Optional[int] = None
    attendance_date: Optional[date] = None
    check_in_time: Optional[datetime] = None
    server_received_at: datetime
    requires_admin_review: bool = False


class DeviceAttendanceBatchResponse(BaseModel):
    device_id: int
    institute_id: int
    total_received: int
    server_ack_at_utc: datetime
    results: list[DeviceAttendanceEventResult]


class DeviceAttendanceReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_generation: str = Field(min_length=1, max_length=128)
    events: list[DeviceAttendanceEventInput] = Field(min_length=1, max_length=100)


class DeviceAttendanceReconcileResponse(BaseModel):
    device_id: int
    institute_id: int
    recovery_generation: str
    total_received: int
    server_ack_at_utc: datetime
    results: list[DeviceAttendanceEventResult]


class DeviceEmbeddingSnapshotItem(BaseModel):
    student_id: int
    embedding_id: int
    model_version: str
    embedding: str
    updated_at: Optional[datetime] = None


class DeviceEmbeddingSnapshotResponse(BaseModel):
    institute_id: int
    model_version: str
    snapshot_cursor: int
    items: list[DeviceEmbeddingSnapshotItem]
    next_after_student_id: Optional[int] = None
    has_more: bool


class DeviceEmbeddingChangeItem(BaseModel):
    change_id: int
    change_type: Literal["UPSERT", "DELETE"]
    student_id: int
    model_version: str
    embedding_id: Optional[int] = None
    embedding: Optional[str] = None
    updated_at: Optional[datetime] = None
    created_at: datetime


class DeviceEmbeddingChangesResponse(BaseModel):
    institute_id: int
    model_version: str
    next_cursor: int
    has_more: bool
    resync_required: bool
    watermark: int
    changes: list[DeviceEmbeddingChangeItem]


class DeviceStudentSnapshotItem(BaseModel):
    student_id: int
    student_name: str
    roll_number: str
    class_name: str
    section_name: str
    student_status: str


class DeviceStudentSnapshotResponse(BaseModel):
    institute_id: int
    snapshot_cursor: int
    items: list[DeviceStudentSnapshotItem]
    next_after_student_id: Optional[int] = None
    has_more: bool


class DeviceStudentChangeItem(BaseModel):
    change_id: int
    change_type: Literal["UPSERT", "DELETE"]
    student_id: int
    student_name: Optional[str] = None
    roll_number: Optional[str] = None
    class_name: Optional[str] = None
    section_name: Optional[str] = None
    student_status: Optional[str] = None
    created_at: datetime


class DeviceStudentChangesResponse(BaseModel):
    institute_id: int
    next_cursor: int
    has_more: bool
    resync_required: bool
    watermark: int
    changes: list[DeviceStudentChangeItem]
