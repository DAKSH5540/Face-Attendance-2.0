import json
import math
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

SUPPORTED_MODEL_VERSIONS: dict[str, int] = {"dlib-128d": 128}


def validate_embedding_vector(embedding: Any, model_version: str) -> str:
    """Validate that ``embedding`` is a JSON list of finite floats matching ``model_version``."""
    if model_version not in SUPPORTED_MODEL_VERSIONS:
        supported = ", ".join(sorted(SUPPORTED_MODEL_VERSIONS))
        raise ValueError(
            f"Unsupported model_version {model_version!r}. Supported: {supported}"
        )
    expected_dim = SUPPORTED_MODEL_VERSIONS[model_version]

    if not isinstance(embedding, str) or not embedding.strip():
        raise ValueError("embedding must be a non-empty JSON array string")

    try:
        parsed = json.loads(embedding, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    except Exception as exc:
        raise ValueError("embedding must be a valid JSON array of finite numbers") from exc

    if not isinstance(parsed, list):
        raise ValueError("embedding must be a JSON array")

    if len(parsed) != expected_dim:
        raise ValueError(
            f"embedding for model_version {model_version!r} must have {expected_dim} dimensions, got {len(parsed)}"
        )

    normalized: list[float] = []
    for idx, val in enumerate(parsed):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"embedding element at index {idx} must be numeric")
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"embedding element at index {idx} must be finite")
        normalized.append(fval)

    return json.dumps(normalized)


class FaceRegistrationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    student_id: int
    embedding: str
    image_count: int
    model_version: str = "dlib-128d"

    @field_validator("model_version")
    @classmethod
    def validate_model_version(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or len(cleaned) > 64:
            raise ValueError("model_version must be between 1 and 64 characters")
        if cleaned not in SUPPORTED_MODEL_VERSIONS:
            supported = ", ".join(sorted(SUPPORTED_MODEL_VERSIONS))
            raise ValueError(
                f"Unsupported model_version {cleaned!r}. Supported: {supported}"
            )
        return cleaned

    @model_validator(mode="after")
    def validate_embedding_dimensions(self) -> "FaceRegistrationCreate":
        self.embedding = validate_embedding_vector(self.embedding, self.model_version)
        return self
