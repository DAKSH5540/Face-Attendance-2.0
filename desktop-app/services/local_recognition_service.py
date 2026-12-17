import ast
import json
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import face_recognition
import numpy as np
from services.local_db import LocalDatabase

THRESHOLD = 0.50
DEFAULT_MODEL_VERSION = "dlib-128d"
SUPPORTED_MODEL_VERSIONS = frozenset({"dlib-128d"})
EMBEDDING_DIM = 128


class LocalRecognitionError(Exception):
    """Base exception for local desktop face recognition errors."""


class DeviceNotReadyError(LocalRecognitionError):
    """Raised when device configuration is missing or device is not ACTIVE."""


class InvalidModelVersionError(LocalRecognitionError):
    """Raised when an unsupported or mismatched model_version is encountered."""


class MalformedEmbeddingError(LocalRecognitionError):
    """Raised when a live or stored embedding vector is invalid."""


@dataclass(frozen=True)
class RecognitionResult:
    recognized: bool
    student_id: Optional[int]
    distance: float
    model_version: str
    message: str


@dataclass(frozen=True)
class AttendanceCaptureResult:
    recognized: bool
    enqueued: bool
    cooldown_active: bool
    student_id: Optional[int]
    distance: float
    model_version: str
    client_event_id: Optional[str]
    device_event_time_utc: Optional[str]
    confidence_score: Optional[float]
    message: str


def _default_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_and_validate_vector(raw: Any, *, source: str) -> np.ndarray:
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise MalformedEmbeddingError(f"{source} embedding string is empty")
        try:
            parsed = json.loads(stripped)
        except Exception:
            try:
                parsed = ast.literal_eval(stripped)
            except Exception as exc:
                raise MalformedEmbeddingError(f"{source} embedding is not valid JSON/list") from exc
    else:
        parsed = raw

    try:
        vec = np.asarray(parsed, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise MalformedEmbeddingError(f"{source} embedding could not be converted to float64") from exc

    if vec.ndim != 1 or vec.shape[0] != EMBEDDING_DIM:
        raise MalformedEmbeddingError(
            f"{source} embedding must be 1D with {EMBEDDING_DIM} dimensions, got shape {vec.shape}"
        )
    if not np.all(np.isfinite(vec)):
        raise MalformedEmbeddingError(f"{source} embedding contains NaN or infinite values")
    return vec


class LocalRecognitionService:
    """Performs offline 128-d face recognition using encrypted SQLite embeddings."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        model_version: str = DEFAULT_MODEL_VERSION,
        threshold: float = THRESHOLD,
        cooldown_seconds: float = 30.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
        utc_clock: Callable[[], datetime] = _default_utc_now,
        distance_fn: Optional[Callable[[list[np.ndarray], np.ndarray], Any]] = None,
    ) -> None:
        if not isinstance(model_version, str) or model_version not in SUPPORTED_MODEL_VERSIONS:
            raise InvalidModelVersionError(
                f"Unsupported model_version: {model_version!r}. Supported: {sorted(SUPPORTED_MODEL_VERSIONS)}"
            )
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or threshold <= 0:
            raise ValueError("threshold must be a positive number")
        if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, (int, float)) or cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be a non-negative number")

        self._local_db = local_db
        self._model_version = model_version
        self._threshold = float(threshold)
        self._cooldown_seconds = float(cooldown_seconds)
        self._monotonic_clock = monotonic_clock
        self._utc_clock = utc_clock
        self._distance_fn = distance_fn or face_recognition.face_distance

        self._cache_lock = threading.RLock()
        self._cached_vectors: list[tuple[int, np.ndarray]] = []
        self._cached_cursor: Optional[int] = None
        self._institute_id: Optional[int] = None

        self._cooldown_lock = threading.Lock()
        self._last_captured_mono: dict[int, float] = {}

    @property
    def cached_count(self) -> int:
        with self._cache_lock:
            return len(self._cached_vectors)

    @property
    def cached_cursor(self) -> Optional[int]:
        with self._cache_lock:
            return self._cached_cursor

    def clear_cache(self) -> None:
        """Clear in-memory recognition vectors and reset cached metadata."""
        with self._cache_lock:
            self._cached_vectors = []
            self._cached_cursor = None
            self._institute_id = None

    def reload_embeddings(self) -> int:
        """Load and decrypt active embeddings from LocalDatabase and swap cache atomically."""
        config = self._local_db.load_device_config()
        if config is None:
            raise DeviceNotReadyError("Local device configuration is missing")

        institute_id = config.get("institute_id")
        if isinstance(institute_id, bool) or not isinstance(institute_id, int) or institute_id <= 0:
            raise DeviceNotReadyError("Device configuration has invalid institute_id")

        device_status = config.get("device_status")
        if device_status != "ACTIVE":
            raise DeviceNotReadyError(
                f"Device is not ACTIVE (current status: {device_status!r})"
            )

        config_model = config.get("model_version")
        if config_model is not None and config_model != self._model_version:
            raise InvalidModelVersionError(
                f"Device configured model_version {config_model!r} does not match {self._model_version!r}"
            )

        records = self._local_db.read_active_embeddings(self._model_version)
        sync_state = self._local_db.get_sync_state(self._model_version)
        new_cursor = int(sync_state["last_cursor"]) if sync_state is not None else None

        new_cache: list[tuple[int, np.ndarray]] = []
        for rec in records:
            student_id = rec.get("student_id")
            if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
                raise MalformedEmbeddingError(f"Invalid student_id in stored embedding: {student_id!r}")
            rec_model = rec.get("model_version")
            if rec_model != self._model_version:
                raise InvalidModelVersionError(
                    f"Stored embedding model_version {rec_model!r} does not match {self._model_version!r}"
                )
            vec = _parse_and_validate_vector(rec.get("embedding"), source=f"stored(student_id={student_id})")
            new_cache.append((student_id, vec))

        with self._cache_lock:
            self._cached_vectors = new_cache
            self._cached_cursor = new_cursor
            self._institute_id = institute_id

        return len(new_cache)

    def recognize_embedding(self, live_embedding: Any) -> RecognitionResult:
        live_vec = _parse_and_validate_vector(live_embedding, source="live")

        with self._cache_lock:
            cache_snapshot = self._cached_vectors

        if not cache_snapshot:
            return RecognitionResult(
                recognized=False,
                student_id=None,
                distance=float("inf"),
                model_version=self._model_version,
                message="Unknown Person",
            )

        best_distance = float("inf")
        best_student_id: Optional[int] = None

        for student_id, stored_vec in cache_snapshot:
            dist = float(self._distance_fn([stored_vec], live_vec)[0])
            if dist < best_distance:
                best_distance = dist
                best_student_id = student_id

        if best_student_id is None or best_distance >= self._threshold:
            return RecognitionResult(
                recognized=False,
                student_id=best_student_id,
                distance=best_distance,
                model_version=self._model_version,
                message="Unknown Person",
            )

        return RecognitionResult(
            recognized=True,
            student_id=best_student_id,
            distance=best_distance,
            model_version=self._model_version,
            message="Face Recognized",
        )

    def recognize_and_enqueue(self, live_embedding: Any) -> AttendanceCaptureResult:
        rec = self.recognize_embedding(live_embedding)
        if not rec.recognized or rec.student_id is None:
            return AttendanceCaptureResult(
                recognized=False,
                enqueued=False,
                cooldown_active=False,
                student_id=rec.student_id,
                distance=rec.distance,
                model_version=rec.model_version,
                client_event_id=None,
                device_event_time_utc=None,
                confidence_score=None,
                message=rec.message,
            )

        with self._cooldown_lock:
            now_mono = self._monotonic_clock()
            last_mono = self._last_captured_mono.get(rec.student_id)
            if last_mono is not None and (now_mono - last_mono) < self._cooldown_seconds:
                return AttendanceCaptureResult(
                    recognized=True,
                    enqueued=False,
                    cooldown_active=True,
                    student_id=rec.student_id,
                    distance=rec.distance,
                    model_version=rec.model_version,
                    client_event_id=None,
                    device_event_time_utc=None,
                    confidence_score=None,
                    message="Attendance cooldown active",
                )

            client_event_id = str(uuid.uuid4())
            event_time_utc = self._utc_clock().astimezone(timezone.utc).isoformat()
            self._local_db.enqueue_attendance(
                student_id=rec.student_id,
                device_event_time_utc=event_time_utc,
                confidence_score=None,
                client_event_id=client_event_id,
            )
            self._last_captured_mono[rec.student_id] = now_mono

        return AttendanceCaptureResult(
            recognized=True,
            enqueued=True,
            cooldown_active=False,
            student_id=rec.student_id,
            distance=rec.distance,
            model_version=rec.model_version,
            client_event_id=client_event_id,
            device_event_time_utc=event_time_utc,
            confidence_score=None,
            message="Attendance queued locally",
        )
