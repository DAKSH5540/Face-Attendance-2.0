from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AttendanceOutcome = Literal[
    "CREATED",
    "ALREADY_MARKED_TODAY",
    "DUPLICATE_EVENT",
    "EVENT_ID_PAYLOAD_MISMATCH",
]


class AttendanceMarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    student_id: int = Field(gt=0)
    client_event_id: Optional[str] = Field(default=None, max_length=64)
    confidence_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    status: bool = True

    @field_validator("client_event_id")
    @classmethod
    def validate_client_event_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("client_event_id must not be empty when provided")
        return cleaned


class AttendanceMarkResponse(BaseModel):
    success: bool
    outcome: AttendanceOutcome
    message: str
    attendance_id: Optional[int] = None
    student_id: int
    attendance_date: date
    check_in_time: Optional[datetime] = None


class AttendanceStatusResponse(BaseModel):
    student_id: int
    attendance_date: date
    marked: bool
    attendance_id: Optional[int] = None
    check_in_time: Optional[datetime] = None


class AttendanceRecordItem(BaseModel):
    id: int
    student_id: int
    roll_number: str
    student_name: str
    class_id: int
    class_name: str
    section_id: int
    section_name: str
    attendance_date: date
    check_in_time: Optional[datetime] = None
    status: bool
    marked_by_user_id: Optional[int] = None
    device_id: Optional[int] = None
    confidence_score: Optional[float] = None
    client_event_id: Optional[str] = None


class AttendanceListResponse(BaseModel):
    items: list[AttendanceRecordItem]
    total: int
    page: int
    limit: int


class StudentAttendanceHistoryResponse(AttendanceListResponse):
    days_present: int
    days_recorded: int
    attendance_rate: float


class DailyAttendanceSummaryResponse(BaseModel):
    attendance_date: date
    timezone: str
    total_active_students: int
    present_count: int
    absent_count: int
    attendance_rate: float


class AttendanceReportRow(BaseModel):
    student_id: int
    roll_number: str
    student_name: str
    class_id: int
    class_name: str
    section_id: int
    section_name: str
    days_present: int
    days_recorded: int
    attendance_rate: float


class AttendanceReportResponse(BaseModel):
    date_from: date
    date_to: date
    class_id: Optional[int] = None
    section_id: Optional[int] = None
    items: list[AttendanceReportRow]


class AttendanceOverallAnalytics(BaseModel):
    enrolled_students: int
    students_with_records: int
    present_records: int
    absent_records: int
    total_records: int
    attendance_rate: float


class ClassAttendanceAnalyticsItem(BaseModel):
    class_id: int
    class_name: str
    enrolled_students: int
    students_with_records: int
    present_records: int
    absent_records: int
    total_records: int
    attendance_rate: float
    low_attendance: bool


class SectionAttendanceAnalyticsItem(BaseModel):
    class_id: int
    class_name: str
    section_id: int
    section_name: str
    enrolled_students: int
    students_with_records: int
    present_records: int
    absent_records: int
    total_records: int
    attendance_rate: float


class DailyAttendanceTrendItem(BaseModel):
    attendance_date: date
    present_records: int
    absent_records: int
    total_records: int
    attendance_rate: float


class AttendanceAnalyticsResponse(BaseModel):
    date_from: date
    date_to: date
    class_id: Optional[int] = None
    section_id: Optional[int] = None
    low_attendance_threshold: float
    overall: AttendanceOverallAnalytics
    classes: list[ClassAttendanceAnalyticsItem]
    sections: list[SectionAttendanceAnalyticsItem]
    daily_trends: list[DailyAttendanceTrendItem]


class AttendanceFilterParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attendance_date: Optional[date] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    class_id: Optional[int] = Field(default=None, gt=0)
    section_id: Optional[int] = Field(default=None, gt=0)
    student_id: Optional[int] = Field(default=None, gt=0)
    status: Optional[bool] = None
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def validate_date_range(self) -> "AttendanceFilterParams":
        if self.date_from is not None and self.date_to is not None:
            if self.date_from > self.date_to:
                raise ValueError("date_from must be <= date_to")
        return self
