import threading
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

import cv2
import face_recognition
import numpy as np

EMBEDDING_DIM = 128

FaceCaptureStatus = Literal["OK", "NO_FACE", "MULTIPLE_FACES"]


class CameraError(Exception):
    """Base exception for desktop camera capture errors."""


class CameraUnavailableError(CameraError):
    """Raised when the camera device cannot be opened."""


class CameraReadError(CameraError):
    """Raised when reading a frame from the camera fails."""


class CameraEncodingError(CameraError):
    """Raised when extracting or validating a 128-d face encoding fails."""


@dataclass(frozen=True)
class FaceCaptureResult:
    status: FaceCaptureStatus
    embedding: Optional[np.ndarray]
    face_count: int
    message: str


def _default_bgr_to_rgb(frame: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)


class CameraService:
    """Captures single-face 128-d RGB embeddings without matching or attendance logic."""

    def __init__(
        self,
        camera_index: int = 0,
        *,
        capture_factory: Optional[Callable[[int], Any]] = None,
        bgr_to_rgb_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None,
        face_locations_fn: Optional[Callable[[np.ndarray], list[Any]]] = None,
        face_encodings_fn: Optional[Callable[[np.ndarray, list[Any]], list[Any]]] = None,
    ) -> None:
        if isinstance(camera_index, bool) or not isinstance(camera_index, int) or camera_index < 0:
            raise ValueError("camera_index must be a non-negative integer")

        self._camera_index = camera_index
        self._capture_factory = capture_factory or cv2.VideoCapture
        self._bgr_to_rgb_fn = bgr_to_rgb_fn or _default_bgr_to_rgb
        self._face_locations_fn = face_locations_fn or face_recognition.face_locations
        self._face_encodings_fn = face_encodings_fn or face_recognition.face_encodings
        self._cap: Optional[Any] = None
        self._last_bgr_frame: Optional[np.ndarray] = None
        self._lock = threading.RLock()

    @property
    def last_bgr_frame(self) -> Optional[np.ndarray]:
        return self._last_bgr_frame

    def __enter__(self) -> "CameraService":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()

    def is_opened(self) -> bool:
        with self._lock:
            if self._cap is None:
                return False
            try:
                return bool(self._cap.isOpened())
            except Exception:
                return False

    def open(self) -> None:
        with self._lock:
            if self.is_opened():
                return

            cap = None
            try:
                cap = self._capture_factory(self._camera_index)
                if cap is None or not cap.isOpened():
                    raise CameraUnavailableError(
                        f"Unable to open camera at index {self._camera_index}"
                    )
                self._cap = cap
            except CameraUnavailableError:
                self._safe_release_handle(cap)
                self._cap = None
                raise
            except Exception as exc:
                self._safe_release_handle(cap)
                self._cap = None
                raise CameraUnavailableError(
                    f"Failed to initialize camera at index {self._camera_index}: {exc}"
                ) from exc

    @staticmethod
    def _safe_release_handle(cap: Optional[Any]) -> None:
        if cap is None:
            return
        try:
            cap.release()
        except Exception:
            pass

    def release(self) -> None:
        with self._lock:
            cap = self._cap
            self._cap = None
            self._last_bgr_frame = None
            self._safe_release_handle(cap)

    def read_preview_frame(self) -> np.ndarray:
        """Read one raw BGR frame for UI preview without running face detection."""
        with self._lock:
            if not self.is_opened():
                raise CameraReadError("Camera is not opened")
            assert self._cap is not None
            try:
                ret, frame = self._cap.read()
            except Exception as exc:
                raise CameraReadError(f"Camera frame read raised an error: {exc}") from exc
            if not ret or frame is None:
                raise CameraReadError("Failed to read frame from camera")
            self._last_bgr_frame = frame
            return frame

    def read_single_face_encoding(self) -> FaceCaptureResult:
        with self._lock:
            if not self.is_opened():
                raise CameraReadError("Camera is not opened")

            assert self._cap is not None
            try:
                ret, frame = self._cap.read()
            except Exception as exc:
                raise CameraReadError(f"Camera frame read raised an error: {exc}") from exc

            if not ret or frame is None:
                raise CameraReadError("Failed to read frame from camera")

            self._last_bgr_frame = frame
            rgb = self._bgr_to_rgb_fn(frame)
        locations = self._face_locations_fn(rgb)
        face_count = len(locations)

        if face_count == 0:
            return FaceCaptureResult(
                status="NO_FACE",
                embedding=None,
                face_count=0,
                message="No face detected",
            )

        if face_count > 1:
            return FaceCaptureResult(
                status="MULTIPLE_FACES",
                embedding=None,
                face_count=face_count,
                message="Multiple faces detected",
            )

        encodings = self._face_encodings_fn(rgb, locations)
        if not encodings:
            raise CameraEncodingError("Face detected but encoding could not be extracted")

        try:
            vec = np.asarray(encodings[0], dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise CameraEncodingError(
                "Extracted face encoding could not be converted to float64"
            ) from exc

        if vec.ndim != 1 or vec.shape[0] != EMBEDDING_DIM:
            raise CameraEncodingError(
                f"Face encoding must be 1D with {EMBEDDING_DIM} dimensions, got shape {vec.shape}"
            )
        if not np.all(np.isfinite(vec)):
            raise CameraEncodingError("Face encoding contains NaN or infinite values")

        return FaceCaptureResult(
            status="OK",
            embedding=vec,
            face_count=1,
            message="Face captured",
        )
