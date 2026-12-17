from pydantic import BaseModel, ConfigDict, field_validator


class ClassroomCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Class name must not be empty")
        return cleaned


class ClassroomUpdate(ClassroomCreate):
    pass
