from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator


class _StudentBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roll_number: str
    name: str
    class_id: int
    section_id: int
    parent_name: Optional[str] = None
    parent_phone: Optional[str] = None

    @field_validator("roll_number")
    @classmethod
    def validate_roll_number(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Roll number must not be empty")
        return cleaned

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Student name must not be empty")
        return cleaned


class StudentCreate(_StudentBase):
    pass


class StudentUpdate(_StudentBase):
    pass


class StudentImportRowResult(BaseModel):
    row_number: int
    name: str
    roll_number: str
    class_name: str
    section_name: str
    parent_name: Optional[str] = None
    parent_phone: Optional[str] = None
    status: Literal["VALID", "CREATED", "SKIPPED", "INVALID"]
    errors: list[str] = []


class StudentImportPreviewResponse(BaseModel):
    total_rows: int
    valid_count: int
    skipped_count: int
    failed_count: int
    rows: list[StudentImportRowResult]


class StudentImportCommitResponse(BaseModel):
    total_rows: int
    created_count: int
    skipped_count: int
    failed_count: int
    rows: list[StudentImportRowResult]
