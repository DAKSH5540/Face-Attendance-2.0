import threading
import time
from typing import Any, Callable, Optional, Sequence

import cv2
import numpy as np
from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage
from services.camera_service import EMBEDDING_DIM, CameraError, CameraService
from services.device_coordinator import (
    CoordinatorNetworkError,
    CoordinatorNotReadyError,
    CoordinatorSecurityError,
    DeviceCoordinator,
)
from services.device_enrollment_service import DeviceEnrollmentService


class SyncWorker(QThread):
    """Runs DeviceCoordinator startup or synchronization operations off the UI thread."""

    finished_ok = Signal(str, object)
    failed = Signal(str, str, str)  # (operation, error_code, message)

    def __init__(
        self,
        coordinator: DeviceCoordinator,
        operation: str,
        *,
        batch_size: int = 100,
        parent: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._operation = operation
        self._batch_size = batch_size

    @property
    def operation(self) -> str:
        return self._operation

    def run(self) -> None:
        try:
            if self._operation == "startup":
                result = self._coordinator.startup()
            elif self._operation == "sync_initial":
                result = self._coordinator.sync_initial_embeddings()
            elif self._operation == "sync_incremental":
                result = self._coordinator.sync_incremental_embeddings()
            elif self._operation == "sync_metadata":
                result = self._coordinator.sync_student_metadata()
            elif self._operation == "upload_attendance":
                result = self._coordinator.upload_pending_attendance(
                    batch_size=self._batch_size
                )
            elif self._operation == "periodic_sync":
                result = self._coordinator.run_periodic_sync(
                    batch_size=self._batch_size
                )
            elif self._operation == "refresh_status":
                result = self._coordinator.get_status()
            else:
                raise ValueError(f"Unsupported sync operation: {self._operation!r}")
            self.finished_ok.emit(self._operation, result)
        except CoordinatorSecurityError as exc:
            self.failed.emit(self._operation, exc.reason, exc.detail)
        except CoordinatorNetworkError as exc:
            self.failed.emit(self._operation, "NETWORK_ERROR", str(exc))
        except Exception as exc:
            self.failed.emit(self._operation, "SYNC_ERROR", str(exc))


class EnrollWorker(QThread):
    """Runs public device enrollment off the UI thread."""

    enrolled_ok = Signal(dict)
    enroll_failed = Signal(str)

    def __init__(
        self,
        enrollment_service: DeviceEnrollmentService,
        *,
        institute_slug: str,
        enrollment_code: str,
        device_identifier: str,
        device_name: str,
        parent: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self._enrollment_service = enrollment_service
        self._institute_slug = institute_slug
        self._enrollment_code = enrollment_code
        self._device_identifier = device_identifier
        self._device_name = device_name

    def run(self) -> None:
        try:
            result = self._enrollment_service.enroll(
                institute_slug=self._institute_slug,
                enrollment_code=self._enrollment_code,
                device_identifier=self._device_identifier,
                device_name=self._device_name,
            )
            self.enrolled_ok.emit(result)
        except Exception as exc:
            self.enroll_failed.emit(str(exc))


def bgr_frame_to_qimage(frame: np.ndarray) -> QImage:
    """Convert an OpenCV BGR ndarray into a detached QImage safe for cross-thread signals."""
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    bytes_per_line = ch * w
    return QImage(rgb.data, w, h, bytes_per_line, QImage.Format_RGB888).copy()


class CameraRecognitionWorker(QThread):
    """Runs throttled camera capture and local recognition off the UI thread."""

    frame_ready = Signal(object)  # QImage
    state_changed = Signal(str)
    recognition_result = Signal(object)  # CoordinatorRecognitionResult
    camera_error = Signal(str)
    security_blocked = Signal(str, str)  # (reason, detail)

    def __init__(
        self,
        coordinator: DeviceCoordinator,
        *,
        recognition_interval_sec: float = 0.30,
        preview_interval_sec: float = 0.05,
        parent: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._recognition_interval = max(0.20, float(recognition_interval_sec))
        self._preview_interval = max(0.02, float(preview_interval_sec))
        self._stop_event = threading.Event()

    def stop(self) -> None:
        """Signal the worker loop to stop cooperatively."""
        self._stop_event.set()
        self.requestInterruption()

    def _should_stop(self) -> bool:
        return self._stop_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        camera = self._coordinator._camera_service
        self.state_changed.emit("CAMERA_STARTING")
        try:
            if not camera.is_opened():
                camera.open()
            self.state_changed.emit("CAMERA_READY")

            last_recog_mono = 0.0
            while not self._should_stop():
                now = time.monotonic()
                if last_recog_mono == 0.0 or (now - last_recog_mono) >= self._recognition_interval:
                    last_recog_mono = now
                    res = self._coordinator.capture_and_recognize()
                    if camera.last_bgr_frame is not None:
                        self.frame_ready.emit(bgr_frame_to_qimage(camera.last_bgr_frame))
                    self.recognition_result.emit(res)
                else:
                    frame = camera.read_preview_frame()
                    self.frame_ready.emit(bgr_frame_to_qimage(frame))

                if self._stop_event.wait(timeout=self._preview_interval):
                    break
        except CoordinatorSecurityError as exc:
            self.security_blocked.emit(exc.reason, exc.detail)
        except CoordinatorNotReadyError as exc:
            self.security_blocked.emit("NOT_READY", str(exc))
        except CameraError as exc:
            self.camera_error.emit(str(exc))
        except Exception as exc:
            self.camera_error.emit(f"Unexpected recognition loop error: {exc}")
        finally:
            camera.release()


class HumanApiWorker(QThread):
    """Runs a human-authenticated API or login operation off the UI thread."""

    finished_ok = Signal(object)
    failed = Signal(str, str)  # (error_code, message)

    def __init__(
        self,
        fn: Callable[[], Any],
        *,
        parent: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
            self.finished_ok.emit(result)
        except Exception as exc:
            code = type(exc).__name__
            self.failed.emit(code, str(exc))


def average_face_embeddings(samples: Sequence[Any]) -> list[float]:
    """Validate 128-d finite face embeddings and return their element-wise mean as floats."""
    if not samples:
        raise ValueError("At least one face embedding sample is required")

    validated: list[np.ndarray] = []
    for idx, sample in enumerate(samples):
        try:
            arr = np.asarray(sample, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Sample {idx} could not be converted to float64") from exc
        if arr.ndim != 1 or arr.shape[0] != EMBEDDING_DIM:
            raise ValueError(
                f"Sample {idx} must be 1D with {EMBEDDING_DIM} dimensions, got shape {arr.shape}"
            )
        if not np.all(np.isfinite(arr)):
            raise ValueError(f"Sample {idx} contains NaN or infinite values")
        validated.append(arr)

    stacked = np.vstack(validated)
    mean_vec = np.mean(stacked, axis=0)
    if mean_vec.ndim != 1 or mean_vec.shape[0] != EMBEDDING_DIM or not np.all(np.isfinite(mean_vec)):
        raise ValueError("Averaged embedding must be a finite 128-dimensional vector")
    return [float(x) for x in mean_vec.tolist()]


def encode_representative_jpeg(
    bgr_frame: np.ndarray,
    *,
    max_dimension: int = 800,
    jpeg_quality: int = 85,
) -> bytes:
    """Encode a copied BGR frame into bounded JPEG bytes in memory."""
    if not isinstance(bgr_frame, np.ndarray) or bgr_frame.ndim != 3:
        raise ValueError("bgr_frame must be a 3-dimensional BGR image array")
    frame_copy = bgr_frame.copy()
    height, width = frame_copy.shape[:2]
    if height <= 0 or width <= 0:
        raise ValueError("bgr_frame must have positive dimensions")
    longest = max(height, width)
    if longest > max_dimension:
        scale = float(max_dimension) / float(longest)
        new_w = max(1, int(round(width * scale)))
        new_h = max(1, int(round(height * scale)))
        frame_copy = cv2.resize(frame_copy, (new_w, new_h), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(
        ".jpg",
        frame_copy,
        [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)],
    )
    if not ok or encoded is None:
        raise ValueError("Failed to encode representative frame to JPEG")
    return bytes(encoded.tobytes())


class FaceRegistrationCaptureWorker(QThread):
    """Captures N valid single-face 128-d samples using the shared CameraService."""

    frame_ready = Signal(object)  # QImage
    progress_updated = Signal(int, int)  # (captured, target)
    validation_warning = Signal(str)
    capture_completed = Signal(object)  # list[float] (128 floats)
    capture_failed = Signal(str)

    def __init__(
        self,
        camera_service: CameraService,
        *,
        target_samples: int = 5,
        capture_interval_sec: float = 0.25,
        preview_interval_sec: float = 0.05,
        parent: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        if isinstance(target_samples, bool) or not isinstance(target_samples, int) or target_samples <= 0:
            raise ValueError("target_samples must be a positive integer")
        self._camera_service = camera_service
        self._target_samples = target_samples
        self._capture_interval = max(0.05, float(capture_interval_sec))
        self._preview_interval = max(0.02, float(preview_interval_sec))
        self._stop_event = threading.Event()
        self._representative_jpeg: Optional[bytes] = None

    @property
    def representative_jpeg(self) -> Optional[bytes]:
        return self._representative_jpeg

    def clear_representative_photo(self) -> None:
        self._representative_jpeg = None

    def stop(self) -> None:
        self._stop_event.set()
        self.requestInterruption()

    def _should_stop(self) -> bool:
        return self._stop_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        samples: list[np.ndarray] = []
        self._representative_jpeg = None
        try:
            if not self._camera_service.is_opened():
                self._camera_service.open()

            last_capture_mono = 0.0
            while not self._should_stop() and len(samples) < self._target_samples:
                now = time.monotonic()
                if last_capture_mono == 0.0 or (now - last_capture_mono) >= self._capture_interval:
                    last_capture_mono = now
                    cap_res = self._camera_service.read_single_face_encoding()
                    if self._camera_service.last_bgr_frame is not None:
                        self.frame_ready.emit(bgr_frame_to_qimage(self._camera_service.last_bgr_frame))
                    if cap_res.status == "OK" and cap_res.embedding is not None:
                        if (
                            self._representative_jpeg is None
                            and self._camera_service.last_bgr_frame is not None
                        ):
                            self._representative_jpeg = encode_representative_jpeg(
                                self._camera_service.last_bgr_frame
                            )
                        samples.append(cap_res.embedding)
                        self.progress_updated.emit(len(samples), self._target_samples)
                    else:
                        self.validation_warning.emit(cap_res.message)
                else:
                    frame = self._camera_service.read_preview_frame()
                    self.frame_ready.emit(bgr_frame_to_qimage(frame))

                if len(samples) >= self._target_samples:
                    break
                if self._stop_event.wait(timeout=self._preview_interval):
                    break

            if not self._should_stop() and len(samples) >= self._target_samples:
                averaged = average_face_embeddings(samples)
                self.capture_completed.emit(averaged)
        except CameraError as exc:
            self.capture_failed.emit(str(exc))
        except Exception as exc:
            self.capture_failed.emit(f"Face capture failed: {exc}")
        finally:
            self._camera_service.release()
