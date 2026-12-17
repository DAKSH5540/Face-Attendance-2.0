import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Protocol
from urllib.parse import urlsplit

from app.core.config import ENROLLMENT_IMAGES_DIR, ENVIRONMENT

logger = logging.getLogger(__name__)

_REPRESENTATIVE_PHOTO_NAMES = (
    "image_1.jpg",
    "image_2.jpg",
    "image_3.jpg",
    "image_4.jpg",
    "image_5.jpg",
    "image_1.jpeg",
    "image_1.png",
)


class StorageConfigurationError(RuntimeError):
    """Raised when object storage is required or misconfigured."""


class StorageBackendError(RuntimeError):
    """Raised when an object storage operation fails at runtime."""


@dataclass(frozen=True)
class StoredPhoto:
    data: bytes
    media_type: str
    filename: str


class EnrollmentPhotoStorage(Protocol):
    def put_student_photo(
        self, institute_id: int, student_id: int, jpeg_bytes: bytes
    ) -> str: ...

    def get_student_photo(
        self, institute_id: int, student_id: int
    ) -> Optional[StoredPhoto]: ...

    def has_student_photo(self, institute_id: int, student_id: int) -> bool: ...

    def list_student_ids_with_photos(
        self, institute_id: int, student_ids: list[int]
    ) -> set[int]: ...


def build_student_photo_key(institute_id: int, student_id: int) -> str:
    """Construct an isolated, backend-derived object key for a student's photo."""
    if not isinstance(institute_id, int) or isinstance(institute_id, bool) or institute_id <= 0:
        raise ValueError("institute_id must be a positive integer")
    if not isinstance(student_id, int) or isinstance(student_id, bool) or student_id <= 0:
        raise ValueError("student_id must be a positive integer")
    return f"institutes/{institute_id}/students/{student_id}/image_1.jpg"


def _restrict_posix_mode(path: Path, mode: int) -> None:
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def resolve_local_student_face_photo(
    student_id: int, root_dir: Optional[Path] = None
) -> Optional[Path]:
    """Return the deterministic representative enrollment photo path if safely inside root_dir."""
    if student_id <= 0:
        return None
    base_root = (
        root_dir
        or Path(os.getenv("ENROLLMENT_IMAGES_DIR", str(ENROLLMENT_IMAGES_DIR)))
    ).resolve()
    student_dir = (base_root / f"student_{student_id}").resolve()
    try:
        student_dir.relative_to(base_root)
    except ValueError:
        return None
    if not student_dir.is_dir():
        return None

    for filename in _REPRESENTATIVE_PHOTO_NAMES:
        candidate = (student_dir / filename).resolve()
        try:
            candidate.relative_to(student_dir)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


class LocalEnrollmentPhotoStorage:
    """Local filesystem enrollment photo storage for desktop dev and tests."""

    def __init__(self, root_dir: Optional[Path] = None) -> None:
        self._root_dir = root_dir

    def _base_root(self) -> Path:
        return (
            self._root_dir
            or Path(os.getenv("ENROLLMENT_IMAGES_DIR", str(ENROLLMENT_IMAGES_DIR)))
        ).resolve()

    def put_student_photo(
        self, institute_id: int, student_id: int, jpeg_bytes: bytes
    ) -> str:
        # Validate tenant and student IDs even on local storage.
        build_student_photo_key(institute_id, student_id)
        base_root = self._base_root()
        base_root.mkdir(parents=True, exist_ok=True)
        _restrict_posix_mode(base_root, 0o700)

        student_dir = (base_root / f"student_{student_id}").resolve()
        try:
            student_dir.relative_to(base_root)
        except ValueError as exc:
            raise StorageBackendError("Invalid student photo directory") from exc

        student_dir.mkdir(parents=True, exist_ok=True)
        _restrict_posix_mode(student_dir, 0o700)

        target_path = (student_dir / "image_1.jpg").resolve()
        try:
            target_path.relative_to(student_dir)
        except ValueError as exc:
            raise StorageBackendError("Invalid target photo path") from exc

        fd, tmp_name = tempfile.mkstemp(
            prefix=".image_1_", suffix=".tmp", dir=str(student_dir)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(jpeg_bytes)
                fp.flush()
                os.fsync(fp.fileno())
            _restrict_posix_mode(tmp_path, 0o600)
            os.replace(tmp_path, target_path)
            _restrict_posix_mode(target_path, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return "image_1.jpg"

    def get_student_photo(
        self, institute_id: int, student_id: int
    ) -> Optional[StoredPhoto]:
        if institute_id <= 0 or student_id <= 0:
            return None
        photo_path = resolve_local_student_face_photo(
            student_id, root_dir=self._root_dir
        )
        if photo_path is None:
            return None
        media_type = (
            "image/png" if photo_path.suffix.lower() == ".png" else "image/jpeg"
        )
        return StoredPhoto(
            data=photo_path.read_bytes(),
            media_type=media_type,
            filename=photo_path.name,
        )

    def has_student_photo(self, institute_id: int, student_id: int) -> bool:
        if institute_id <= 0 or student_id <= 0:
            return False
        return (
            resolve_local_student_face_photo(student_id, root_dir=self._root_dir)
            is not None
        )

    def list_student_ids_with_photos(
        self, institute_id: int, student_ids: list[int]
    ) -> set[int]:
        if institute_id <= 0:
            return set()
        return {
            sid
            for sid in student_ids
            if sid > 0
            and resolve_local_student_face_photo(sid, root_dir=self._root_dir)
            is not None
        }


def _is_not_found_error(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", "")).strip()
        status_code = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("NoSuchKey", "404", "NotFound") or status_code == 404:
            return True
    return False


class S3CompatiblePhotoStorage:
    """Private S3-compatible (Cloudflare R2) enrollment photograph storage."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        s3_client: Optional[Any] = None,
    ) -> None:
        if not bucket or not bucket.strip():
            raise StorageConfigurationError("S3_BUCKET must be configured.")
        if not endpoint_url or not endpoint_url.strip():
            raise StorageConfigurationError("S3_ENDPOINT_URL must be configured.")
        parsed = urlsplit(endpoint_url.strip())
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        if scheme not in ("https", "http") or not parsed.netloc:
            raise StorageConfigurationError("S3_ENDPOINT_URL must be a valid URL.")
        if scheme == "http" and hostname not in ("localhost", "127.0.0.1"):
            raise StorageConfigurationError(
                "S3_ENDPOINT_URL must use HTTPS outside local development."
            )
        if not access_key_id or not access_key_id.strip():
            raise StorageConfigurationError("S3_ACCESS_KEY_ID must be configured.")
        if not secret_access_key or not secret_access_key.strip():
            raise StorageConfigurationError("S3_SECRET_ACCESS_KEY must be configured.")

        self._bucket = bucket.strip()
        self._endpoint_url = endpoint_url.strip().rstrip("/")
        self._region = (region or "auto").strip() or "auto"
        self._client = s3_client or self._build_client(
            endpoint_url=self._endpoint_url,
            access_key_id=access_key_id.strip(),
            secret_access_key=secret_access_key.strip(),
            region=self._region,
        )

    @staticmethod
    def _build_client(
        *,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        region: str,
    ) -> Any:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise StorageConfigurationError(
                "boto3 is required when STORAGE_BACKEND=r2 or s3."
            ) from exc

        return boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
            config=Config(
                signature_version="s3v4",
                connect_timeout=5,
                read_timeout=15,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

    def put_student_photo(
        self, institute_id: int, student_id: int, jpeg_bytes: bytes
    ) -> str:
        key = build_student_photo_key(institute_id, student_id)
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=jpeg_bytes,
                ContentType="image/jpeg",
            )
        except Exception as exc:
            logger.warning(
                "Object storage upload failed (%s)", type(exc).__name__
            )
            raise StorageBackendError("Enrollment photo storage unavailable") from exc
        return "image_1.jpg"

    def get_student_photo(
        self, institute_id: int, student_id: int
    ) -> Optional[StoredPhoto]:
        key = build_student_photo_key(institute_id, student_id)
        try:
            obj = self._client.get_object(Bucket=self._bucket, Key=key)
            body = obj["Body"]
            data = body.read()
            if hasattr(body, "close"):
                body.close()
        except Exception as exc:
            if _is_not_found_error(exc):
                return None
            logger.warning(
                "Object storage retrieval failed (%s)", type(exc).__name__
            )
            raise StorageBackendError("Enrollment photo storage unavailable") from exc

        return StoredPhoto(
            data=data,
            media_type="image/jpeg",
            filename="image_1.jpg",
        )

    def has_student_photo(self, institute_id: int, student_id: int) -> bool:
        key = build_student_photo_key(institute_id, student_id)
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
            return True
        except Exception as exc:
            if _is_not_found_error(exc):
                return False
            logger.warning(
                "Object storage head_object failed (%s)", type(exc).__name__
            )
            raise StorageBackendError("Enrollment photo storage unavailable") from exc

    def list_student_ids_with_photos(
        self, institute_id: int, student_ids: list[int]
    ) -> set[int]:
        if institute_id <= 0 or not student_ids:
            return set()
        target_ids = {sid for sid in student_ids if sid > 0}
        if not target_ids:
            return set()

        prefix = f"institutes/{institute_id}/students/"
        found: set[int] = set()
        continuation_token: Optional[str] = None
        try:
            while True:
                kwargs: dict[str, Any] = {
                    "Bucket": self._bucket,
                    "Prefix": prefix,
                }
                if continuation_token:
                    kwargs["ContinuationToken"] = continuation_token
                resp = self._client.list_objects_v2(**kwargs)
                for item in resp.get("Contents", []) or []:
                    key = str(item.get("Key", ""))
                    if not key.startswith(prefix) or not key.endswith("/image_1.jpg"):
                        continue
                    rel = key[len(prefix) : -len("/image_1.jpg")]
                    if rel.isdigit():
                        sid = int(rel)
                        if sid in target_ids:
                            found.add(sid)
                if not resp.get("IsTruncated"):
                    break
                continuation_token = resp.get("NextContinuationToken")
                if not continuation_token:
                    break
        except Exception as exc:
            logger.warning(
                "Object storage list_objects_v2 failed (%s)", type(exc).__name__
            )
            raise StorageBackendError("Enrollment photo storage unavailable") from exc
        return found


def get_enrollment_photo_storage() -> EnrollmentPhotoStorage:
    """Resolve the configured enrollment photo storage backend safely."""
    backend = os.getenv("STORAGE_BACKEND", "local").strip().lower() or "local"
    require_object_storage = os.getenv(
        "REQUIRE_OBJECT_STORAGE", "false"
    ).strip().lower() in ("1", "true", "yes")

    if backend in ("r2", "s3"):
        return S3CompatiblePhotoStorage(
            bucket=os.getenv("S3_BUCKET", ""),
            endpoint_url=os.getenv("S3_ENDPOINT_URL", ""),
            access_key_id=os.getenv("S3_ACCESS_KEY_ID", ""),
            secret_access_key=os.getenv("S3_SECRET_ACCESS_KEY", ""),
            region=os.getenv("S3_REGION", "auto"),
        )

    if backend == "local":
        if ENVIRONMENT == "production" and require_object_storage:
            raise StorageConfigurationError(
                "Production startup blocked: STORAGE_BACKEND=r2 is required when REQUIRE_OBJECT_STORAGE=true."
            )
        return LocalEnrollmentPhotoStorage()

    raise StorageConfigurationError(
        f"Unsupported STORAGE_BACKEND '{backend}'. Expected 'local', 'r2', or 's3'."
    )
