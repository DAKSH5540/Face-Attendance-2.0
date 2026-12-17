import sys
import unittest
from pathlib import Path
from typing import Any, Optional

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from services.camera_service import (  # noqa: E402
    CameraEncodingError,
    CameraReadError,
    CameraService,
    CameraUnavailableError,
)


class FakeVideoCapture:
    def __init__(
        self,
        *,
        opened: bool = True,
        frames: Optional[list[tuple[bool, Any]]] = None,
        read_error: Optional[Exception] = None,
    ) -> None:
        self._opened = opened
        self._frames = list(frames or [])
        self._read_error = read_error
        self.release_calls = 0

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, Any]:
        if self._read_error is not None:
            raise self._read_error
        if not self._frames:
            return False, None
        return self._frames.pop(0)

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class TestPhaseE52c3CameraService(unittest.TestCase):
    def _sample_bgr_frame(self) -> np.ndarray:
        # 4x4 BGR image where B=10, G=20, R=30
        frame = np.zeros((4, 4, 3), dtype=np.uint8)
        frame[:, :, 0] = 10
        frame[:, :, 1] = 20
        frame[:, :, 2] = 30
        return frame

    def _valid_128_vec(self) -> np.ndarray:
        return np.linspace(0.0, 1.0, 128, dtype=np.float64)

    def test_01_successful_camera_opening_and_is_opened(self):
        cap = FakeVideoCapture(opened=True)
        svc = CameraService(camera_index=0, capture_factory=lambda idx: cap)
        self.assertFalse(svc.is_opened())
        svc.open()
        self.assertTrue(svc.is_opened())
        svc.release()
        self.assertFalse(svc.is_opened())
        self.assertEqual(cap.release_calls, 1)

    def test_02_camera_unavailable_raises_and_releases(self):
        cap = FakeVideoCapture(opened=False)
        svc = CameraService(camera_index=0, capture_factory=lambda idx: cap)
        with self.assertRaises(CameraUnavailableError):
            svc.open()
        self.assertFalse(svc.is_opened())
        self.assertEqual(cap.release_calls, 1)

    def test_03_failed_frame_read_raises_camera_read_error(self):
        cap = FakeVideoCapture(opened=True, frames=[(False, None)])
        svc = CameraService(camera_index=0, capture_factory=lambda idx: cap)
        svc.open()
        with self.assertRaises(CameraReadError):
            svc.read_single_face_encoding()
        svc.release()

    def test_04_bgr_to_rgb_conversion_used_before_face_detection(self):
        bgr_frame = self._sample_bgr_frame()
        cap = FakeVideoCapture(opened=True, frames=[(True, bgr_frame)])
        observed_rgb_pixels: list[tuple[int, int, int]] = []

        def fake_locations(rgb_img: np.ndarray):
            observed_rgb_pixels.append(tuple(int(x) for x in rgb_img[0, 0]))
            return []

        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=fake_locations,
        )
        svc.open()
        res = svc.read_single_face_encoding()
        self.assertEqual(res.status, "NO_FACE")
        # BGR (10, 20, 30) -> RGB (30, 20, 10)
        self.assertEqual(observed_rgb_pixels, [(30, 20, 10)])
        svc.release()

    def test_05_no_face_returns_no_face_result(self):
        cap = FakeVideoCapture(opened=True, frames=[(True, self._sample_bgr_frame())])
        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=lambda rgb: [],
            face_encodings_fn=lambda rgb, locs: [],
        )
        svc.open()
        res = svc.read_single_face_encoding()
        self.assertEqual(res.status, "NO_FACE")
        self.assertIsNone(res.embedding)
        self.assertEqual(res.face_count, 0)
        svc.release()

    def test_06_multiple_faces_returns_multiple_faces_without_picking_one(self):
        cap = FakeVideoCapture(opened=True, frames=[(True, self._sample_bgr_frame())])
        encoding_called = {"called": False}

        def fake_encodings(rgb, locs):
            encoding_called["called"] = True
            return [self._valid_128_vec()]

        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=lambda rgb: [(0, 10, 10, 0), (20, 30, 30, 20)],
            face_encodings_fn=fake_encodings,
        )
        svc.open()
        res = svc.read_single_face_encoding()
        self.assertEqual(res.status, "MULTIPLE_FACES")
        self.assertIsNone(res.embedding)
        self.assertEqual(res.face_count, 2)
        self.assertFalse(encoding_called["called"])
        svc.release()

    def test_07_single_face_returns_valid_128d_float64_embedding(self):
        expected = self._valid_128_vec()
        cap = FakeVideoCapture(opened=True, frames=[(True, self._sample_bgr_frame())])
        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=lambda rgb: [(1, 3, 3, 1)],
            face_encodings_fn=lambda rgb, locs: [expected],
        )
        svc.open()
        res = svc.read_single_face_encoding()
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.face_count, 1)
        self.assertIsNotNone(res.embedding)
        self.assertEqual(res.embedding.dtype, np.float64)
        self.assertEqual(res.embedding.shape, (128,))
        np.testing.assert_allclose(res.embedding, expected)
        svc.release()

    def test_08_invalid_embedding_dimensions_rejected(self):
        cap = FakeVideoCapture(opened=True, frames=[(True, self._sample_bgr_frame())])
        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=lambda rgb: [(1, 3, 3, 1)],
            face_encodings_fn=lambda rgb, locs: [np.zeros(64, dtype=np.float64)],
        )
        svc.open()
        with self.assertRaises(CameraEncodingError):
            svc.read_single_face_encoding()
        svc.release()

    def test_09_non_finite_embedding_values_rejected(self):
        bad_vec = self._valid_128_vec()
        bad_vec[10] = float("nan")
        cap = FakeVideoCapture(opened=True, frames=[(True, self._sample_bgr_frame())])
        svc = CameraService(
            capture_factory=lambda idx: cap,
            face_locations_fn=lambda rgb: [(1, 3, 3, 1)],
            face_encodings_fn=lambda rgb, locs: [bad_vec],
        )
        svc.open()
        with self.assertRaises(CameraEncodingError):
            svc.read_single_face_encoding()
        svc.release()

    def test_10_camera_release_after_exceptions_via_context_manager(self):
        cap = FakeVideoCapture(opened=True, read_error=RuntimeError("USB disconnect"))
        svc = CameraService(capture_factory=lambda idx: cap)
        with self.assertRaises(CameraReadError):
            with svc:
                svc.read_single_face_encoding()
        self.assertFalse(svc.is_opened())
        self.assertEqual(cap.release_calls, 1)

    def test_11_repeated_release_and_safe_shutdown(self):
        cap = FakeVideoCapture(opened=True)
        svc = CameraService(capture_factory=lambda idx: cap)
        svc.open()
        svc.release()
        svc.release()
        self.assertFalse(svc.is_opened())
        self.assertEqual(cap.release_calls, 1)


if __name__ == "__main__":
    unittest.main()
