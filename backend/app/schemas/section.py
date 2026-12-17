from pydantic import BaseModel, ConfigDict, field_validator


class SectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    class_id: int

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Section name must not be empty")
        return cleaned


class SectionUpdate(SectionCreate):
    pass
