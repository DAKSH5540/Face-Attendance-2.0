import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from config import (
    CLOCK_SKEW_TOLERANCE_SECONDS,
    EMBEDDING_CACHE_MAX_AGE_SECONDS,
    METADATA_CACHE_MAX_AGE_SECONDS,
    OFFLINE_AUTH_MAX_AGE_SECONDS,
)

from services.attendance_reconciliation_service import (
    AttendanceReconciliationService,
    ReconciliationError,
)
from services.attendance_sync_service import (
    AttendanceAuthenticationError,
    AttendanceNetworkError,
    AttendanceRetryableServerError,
    AttendanceSyncService,
)
from services.camera_service import CameraService, FaceCaptureStatus
from services.device_auth_service import (
    DeviceAccessDeniedError,
    DeviceAuthError,
    DeviceAuthService,
    DeviceConfigMissingError,
    DeviceInvalidCredentialsError,
    DeviceNetworkError,
    DeviceSecretMissingError,
)
from services.embedding_sync_service import (
    EmbeddingSyncService,
    SyncAuthenticationError,
    SyncNetworkError,
)
from services.local_db import LocalDatabase
from services.local_recognition_service import (
    DeviceNotReadyError,
    LocalRecognitionService,
)
from services.student_metadata_sync_service import (
    StudentMetadataSyncService,
    StudentSyncAuthenticationError,
    StudentSyncNetworkError,
)

logger = logging.getLogger(__name__)


class CoordinatorError(Exception):
    """Base exception for DeviceCoordinator errors."""


class CoordinatorNotReadyError(CoordinatorError):
    """Raised when an operation requires the coordinator to be ready."""


class CoordinatorNetworkError(CoordinatorError):
    """Raised when startup/sync fails due to network without trustworthy offline state."""


class CoordinatorSecurityError(CoordinatorError):
    """Raised when device/institute authorization fails (revoked, suspended, unapproved, 401)."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


@dataclass(frozen=True)
class CoordinatorStatus:
    ready: bool
    server_authorized: bool
    offline_mode: bool
    block_reason: Optional[str]
    device_status: Optional[str]
    cached_embeddings: int
    last_cursor: int
    last_sync_at: Optional[str]
    pending_attendance: int
    synced_attendance: int
    terminal_rejected_attendance: int
    camera_opened: bool
    last_error: Optional[str]
    initial_sync_complete: bool = False
    embedding_cache_available: bool = False
    metadata_cache_available: bool = False
    metadata_cursor: int = 0
    metadata_last_sync_at: Optional[str] = None
    metadata_degraded: bool = False
    last_embedding_sync_at: Optional[str] = None
    last_metadata_sync_at: Optional[str] = None
    last_attendance_upload_at: Optional[str] = None
    sync_state: str = "IDLE"
    last_authorized_at: Optional[str] = None
    offline_auth_expires_at: Optional[str] = None
    auth_fresh: bool = False
    embedding_fresh: bool = False
    metadata_fresh: bool = False
    reconciliation_active: bool = False
    reconciliation_in_progress: bool = False
    reconciliation_generation: Optional[str] = None
    reconciliation_completed: bool = False
    reconciliation_events_checked: int = 0
    reconciliation_events_restored: int = 0
    reconciliation_events_already_present: int = 0
    reconciliation_events_admin_review: int = 0
    reconciliation_last_error: Optional[str] = None


@dataclass(frozen=True)
class CoordinatorRecognitionResult:
    capture_status: FaceCaptureStatus
    recognized: bool
    enqueued: bool
    cooldown_active: bool
    student_id: Optional[int]
    distance: Optional[float]
    client_event_id: Optional[str]
    message: str
    student_name: Optional[str] = None
    roll_number: Optional[str] = None
    class_name: Optional[str] = None
    section_name: Optional[str] = None
    student_status: Optional[str] = None
    metadata_available: bool = False


def _default_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _classify_security_reason(exc: Exception) -> str:
    msg = str(exc).lower()
    if "institute" in msg and ("not approved" in msg or "suspended" in msg or "pending" in msg):
        return "INSTITUTE_NOT_APPROVED"
    if "revoked" in msg:
        return "DEVICE_REVOKED"
    if "suspended" in msg:
        return "DEVICE_SUSPENDED"
    if isinstance(exc, (DeviceInvalidCredentialsError, DeviceConfigMissingError, DeviceSecretMissingError)):
        return "AUTH_INVALID"
    if "401" in msg or "invalid" in msg or "expired" in msg:
        return "AUTH_INVALID"
    return "DEVICE_NOT_ACTIVE"


class DeviceCoordinator:
    """Orchestrates device auth, embedding sync, recognition cache, camera, and attendance upload."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        auth_service: DeviceAuthService,
        embedding_sync_service: EmbeddingSyncService,
        attendance_sync_service: AttendanceSyncService,
        recognition_service: LocalRecognitionService,
        camera_service: CameraService,
        student_metadata_sync_service: Optional[StudentMetadataSyncService] = None,
        reconciliation_service: Optional[AttendanceReconciliationService] = None,
        model_version: str = "dlib-128d",
        utc_clock: Callable[[], datetime] = _default_utc_now,
        offline_auth_max_age_seconds: int = OFFLINE_AUTH_MAX_AGE_SECONDS,
        embedding_cache_max_age_seconds: int = EMBEDDING_CACHE_MAX_AGE_SECONDS,
        metadata_cache_max_age_seconds: int = METADATA_CACHE_MAX_AGE_SECONDS,
        clock_skew_tolerance_seconds: int = CLOCK_SKEW_TOLERANCE_SECONDS,
    ) -> None:
        self._local_db = local_db
        self._auth_service = auth_service
        self._embedding_sync_service = embedding_sync_service
        self._attendance_sync_service = attendance_sync_service
        self._recognition_service = recognition_service
        self._camera_service = camera_service
        self._student_metadata_sync_service = student_metadata_sync_service
        self._reconciliation_service = reconciliation_service
        self._model_version = model_version
        self._utc_clock = utc_clock
        self._offline_auth_max_age_seconds = max(0, int(offline_auth_max_age_seconds))
        self._embedding_cache_max_age_seconds = max(0, int(embedding_cache_max_age_seconds))
        self._metadata_cache_max_age_seconds = max(0, int(metadata_cache_max_age_seconds))
        self._clock_skew_tolerance_seconds = max(0, int(clock_skew_tolerance_seconds))

        self._state_lock = threading.RLock()
        self._ready = False
        self._server_authorized = False
        self._offline_mode = False
        self._block_reason: Optional[str] = None
        self._last_error: Optional[str] = None
        self._initial_sync_complete = False
        self._metadata_degraded = False
        self._identity_generation = 0
        self._last_embedding_sync_at: Optional[str] = None
        self._last_metadata_sync_at: Optional[str] = None
        self._last_attendance_upload_at: Optional[str] = None
        self._sync_running: bool = False

    @property
    def camera_service(self) -> CameraService:
        """Public accessor for the shared CameraService."""
        return self._camera_service

    def _invalidate_for_security(self, reason: str, detail: str) -> None:
        """Immediately halt recognition, clear in-memory cache, and release camera; preserve queue & secret."""
        with self._state_lock:
            self._ready = False
            self._server_authorized = False
            self._offline_mode = False
            self._block_reason = reason
            self._last_error = detail
            self._initial_sync_complete = False
        self._recognition_service.clear_cache()
        self._camera_service.release()
        logger.warning("Coordinator invalidated (%s): %s", reason, detail)

    def _evaluate_offline_policy(
        self,
        config: Optional[dict[str, Any]],
        now_utc: datetime,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "allowed": False,
            "block_reason": None,
            "block_detail": None,
            "clock_skew_detected": False,
            "auth_fresh": False,
            "auth_expires_at": None,
            "embedding_fresh": False,
            "metadata_fresh": False,
        }
        if config is None:
            result["block_reason"] = "AUTH_INVALID"
            result["block_detail"] = "Local device configuration is missing"
            return result

        inst_id = config.get("institute_id")
        if isinstance(inst_id, bool) or not isinstance(inst_id, int) or inst_id <= 0:
            result["block_reason"] = "AUTH_INVALID"
            result["block_detail"] = "Invalid institute_id in device configuration"
            return result

        dev_status = config.get("device_status")
        if dev_status == "SUSPENDED":
            result["block_reason"] = "DEVICE_SUSPENDED"
            result["block_detail"] = "Device is suspended"
            return result
        if dev_status == "REVOKED":
            result["block_reason"] = "DEVICE_REVOKED"
            result["block_detail"] = "Device is revoked"
            return result
        if dev_status != "ACTIVE":
            result["block_reason"] = "DEVICE_NOT_ACTIVE"
            result["block_detail"] = f"Device status is {dev_status!r}"
            return result

        last_seen = _parse_utc_iso(config.get("last_seen_utc"))
        if (
            last_seen is not None
            and (last_seen - now_utc).total_seconds() > self._clock_skew_tolerance_seconds
        ):
            result["clock_skew_detected"] = True
            result["block_reason"] = "CLOCK_SKEW_DETECTED"
            result["block_detail"] = "System clock moved backwards beyond allowed tolerance"
            return result

        # A. Device authorization freshness
        auth_dt = _parse_utc_iso(config.get("last_authorized_at"))
        if auth_dt is None:
            auth_reason = "OFFLINE_AUTH_MISSING"
            auth_detail = "No valid offline device authorization timestamp"
        elif (auth_dt - now_utc).total_seconds() > self._clock_skew_tolerance_seconds:
            result["clock_skew_detected"] = True
            result["block_reason"] = "CLOCK_SKEW_DETECTED"
            result["block_detail"] = "Device authorization timestamp is in the future"
            return result
        else:
            expires_dt = auth_dt + timedelta(seconds=self._offline_auth_max_age_seconds)
            result["auth_expires_at"] = expires_dt.isoformat()
            if (now_utc - auth_dt).total_seconds() > self._offline_auth_max_age_seconds:
                auth_reason = "OFFLINE_AUTH_EXPIRED"
                auth_detail = "Offline device authorization has expired"
            else:
                result["auth_fresh"] = True
                auth_reason = None
                auth_detail = None

        # B. Embedding cache freshness & snapshot completeness
        sync_state = self._local_db.get_sync_state(self._model_version)
        if sync_state is None:
            emb_reason = "EMBEDDING_CACHE_MISSING"
            emb_detail = "No embedding synchronization state exists"
        elif bool(sync_state.get("snapshot_in_progress")):
            emb_reason = "EMBEDDING_SNAPSHOT_INCOMPLETE"
            emb_detail = "Embedding snapshot is incomplete"
        else:
            emb_dt = _parse_utc_iso(sync_state.get("updated_at"))
            if emb_dt is None:
                emb_reason = "EMBEDDING_TIMESTAMP_MISSING"
                emb_detail = "Embedding synchronization timestamp is missing or invalid"
            elif (emb_dt - now_utc).total_seconds() > self._clock_skew_tolerance_seconds:
                result["clock_skew_detected"] = True
                result["block_reason"] = "CLOCK_SKEW_DETECTED"
                result["block_detail"] = "Embedding synchronization timestamp is in the future"
                return result
            elif (now_utc - emb_dt).total_seconds() > self._embedding_cache_max_age_seconds:
                emb_reason = "EMBEDDING_CACHE_EXPIRED"
                emb_detail = "Local embedding cache has expired"
            else:
                result["embedding_fresh"] = True
                emb_reason = None
                emb_detail = None

        # C. Student metadata freshness & snapshot completeness (independent; degrades display)
        if self._student_metadata_sync_service is None:
            result["metadata_fresh"] = True
        else:
            meta_state = self._local_db.get_student_sync_state()
            if meta_state is not None and not bool(meta_state.get("snapshot_in_progress")):
                meta_dt = _parse_utc_iso(meta_state.get("updated_at"))
                if (
                    meta_dt is not None
                    and (meta_dt - now_utc).total_seconds() <= self._clock_skew_tolerance_seconds
                    and (now_utc - meta_dt).total_seconds() <= self._metadata_cache_max_age_seconds
                ):
                    result["metadata_fresh"] = True

        if not result["auth_fresh"]:
            result["block_reason"] = auth_reason
            result["block_detail"] = auth_detail
            return result
        if not result["embedding_fresh"]:
            result["block_reason"] = emb_reason
            result["block_detail"] = emb_detail
            return result

        result["allowed"] = True
        return result

    def _has_trustworthy_metadata_cache(self) -> bool:
        meta_state = self._local_db.get_student_sync_state()
        return meta_state is not None and not bool(meta_state.get("snapshot_in_progress"))

    def _has_trustworthy_offline_state(self, config: Optional[dict[str, Any]]) -> bool:
        now_utc = self._utc_clock().astimezone(timezone.utc)
        return bool(self._evaluate_offline_policy(config, now_utc)["allowed"])

    def _config_identity(self, config: Optional[dict[str, Any]]) -> Optional[tuple[int, str, str]]:
        if config is None:
            return None
        inst_id = config.get("institute_id")
        slug = config.get("institute_slug")
        dev_id = config.get("device_identifier")
        if isinstance(inst_id, bool) or not isinstance(inst_id, int) or inst_id <= 0:
            return None
        if not isinstance(slug, str) or not isinstance(dev_id, str):
            return None
        return (inst_id, slug, dev_id)

    def _ensure_same_identity_generation(
        self,
        expected_generation: int,
        expected_identity: tuple[int, str, str],
    ) -> None:
        current_cfg = self._local_db.load_device_config()
        current_identity = self._config_identity(current_cfg)
        with self._state_lock:
            gen_mismatch = self._identity_generation != expected_generation
        if gen_mismatch or current_identity != expected_identity:
            self._invalidate_for_security(
                "IDENTITY_CHANGED",
                "Device identity changed during startup",
            )
            raise CoordinatorSecurityError(
                "IDENTITY_CHANGED",
                "Device identity changed during startup",
            )

    def startup(self) -> CoordinatorStatus:
        """Run controlled startup: config -> auth -> /device/me -> sync -> reload cache -> ready."""
        with self._local_db.sync_gate.sync_session():
            return self._startup_gated()

    def _startup_gated(self) -> CoordinatorStatus:
        with self._state_lock:
            start_generation = self._identity_generation

        config = self._local_db.load_device_config()
        if config is None:
            self._invalidate_for_security("AUTH_INVALID", "Local device configuration is missing")
            raise CoordinatorSecurityError("AUTH_INVALID", "Local device configuration is missing")

        inst_id = config.get("institute_id")
        if isinstance(inst_id, bool) or not isinstance(inst_id, int) or inst_id <= 0:
            self._invalidate_for_security("AUTH_INVALID", "Invalid institute_id in device configuration")
            raise CoordinatorSecurityError("AUTH_INVALID", "Invalid institute_id in device configuration")

        start_identity = self._config_identity(config)
        assert start_identity is not None

        try:
            self._auth_service.get_valid_token()
            me = self._auth_service.verify_device_session()
            if me.get("status") != "ACTIVE":
                reason = f"DEVICE_{me.get('status')}" if me.get("status") in ("SUSPENDED", "REVOKED") else "DEVICE_NOT_ACTIVE"
                detail = f"Device status is {me.get('status')!r}"
                self._invalidate_for_security(reason, detail)
                raise CoordinatorSecurityError(reason, detail)

            self._embedding_sync_service.sync(model_version=self._model_version)
            self._recognition_service.reload_embeddings()
            now_iso = self._utc_clock().astimezone(timezone.utc).isoformat()
            self._local_db.observe_utc_timestamp(now_utc=now_iso)

            metadata_degraded = False
            metadata_error: Optional[str] = None
            if self._student_metadata_sync_service is not None:
                try:
                    self._student_metadata_sync_service.sync()
                except StudentSyncNetworkError as meta_exc:
                    # Preserve valid embedding cache, metadata cache, and attendance queue
                    metadata_degraded = True
                    metadata_error = str(meta_exc)

            if self._reconciliation_service is not None and me.get("recovery_status") == "active":
                try:
                    self._reconciliation_service.reconcile_from_device_me(me)
                except ReconciliationError as rec_exc:
                    logger.warning("Attendance reconciliation deferred during startup: %s", rec_exc)

            self._ensure_same_identity_generation(start_generation, start_identity)
            with self._state_lock:
                self._ready = True
                self._server_authorized = not metadata_degraded
                self._offline_mode = False
                self._block_reason = None
                self._last_error = metadata_error
                self._metadata_degraded = metadata_degraded
                self._initial_sync_complete = not metadata_degraded
                self._last_embedding_sync_at = now_iso
                if not metadata_degraded and self._student_metadata_sync_service is not None:
                    self._last_metadata_sync_at = now_iso
            return self.get_status()

        except (DeviceNetworkError, SyncNetworkError) as exc:
            # Offline fallback only if device authorization and embedding cache satisfy freshness policy
            latest_cfg = self._local_db.load_device_config()
            now_utc = self._utc_clock().astimezone(timezone.utc)
            policy = self._evaluate_offline_policy(latest_cfg, now_utc)
            if not policy["clock_skew_detected"] and latest_cfg is not None:
                self._local_db.observe_utc_timestamp(now_utc=now_utc.isoformat())

            if policy["allowed"]:
                try:
                    self._recognition_service.reload_embeddings()
                except DeviceNotReadyError as rec_exc:
                    reason = _classify_security_reason(rec_exc)
                    self._invalidate_for_security(reason, str(rec_exc))
                    raise CoordinatorSecurityError(reason, str(rec_exc)) from rec_exc

                meta_ok = bool(policy["metadata_fresh"])
                self._ensure_same_identity_generation(start_generation, start_identity)
                with self._state_lock:
                    self._ready = True
                    self._server_authorized = False
                    self._offline_mode = True
                    self._block_reason = None
                    self._last_error = str(exc)
                    self._metadata_degraded = not meta_ok
                    self._initial_sync_complete = meta_ok
                return self.get_status()

            block_reason = policy["block_reason"] or "NETWORK_UNAVAILABLE_NO_CACHE"
            block_detail = policy["block_detail"] or str(exc)
            self._invalidate_for_security(block_reason, block_detail)
            if block_reason in (
                "DEVICE_SUSPENDED",
                "DEVICE_REVOKED",
                "DEVICE_NOT_ACTIVE",
                "CLOCK_SKEW_DETECTED",
                "OFFLINE_AUTH_EXPIRED",
                "OFFLINE_AUTH_MISSING",
                "EMBEDDING_CACHE_EXPIRED",
                "EMBEDDING_CACHE_MISSING",
                "EMBEDDING_SNAPSHOT_INCOMPLETE",
                "EMBEDDING_TIMESTAMP_MISSING",
            ):
                raise CoordinatorSecurityError(block_reason, block_detail) from exc
            raise CoordinatorNetworkError(
                f"Network unavailable and no trustworthy prior authorization state exists: {exc}"
            ) from exc

        except (
            DeviceInvalidCredentialsError,
            DeviceAccessDeniedError,
            DeviceConfigMissingError,
            DeviceSecretMissingError,
            DeviceAuthError,
            SyncAuthenticationError,
            StudentSyncAuthenticationError,
        ) as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc

        except DeviceNotReadyError as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc

    def sync_initial_embeddings(self) -> dict[str, Any]:
        try:
            res = self._embedding_sync_service.sync_full_snapshot(model_version=self._model_version)
            self._recognition_service.reload_embeddings()
            with self._state_lock:
                self._server_authorized = True
                self._offline_mode = False
                self._last_error = None
            return res
        except (SyncAuthenticationError, DeviceNotReadyError) as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc
        except SyncNetworkError as exc:
            with self._state_lock:
                self._server_authorized = False
                self._offline_mode = self._ready
                self._last_error = str(exc)
            raise CoordinatorNetworkError(str(exc)) from exc

    def sync_incremental_embeddings(self) -> dict[str, Any]:
        try:
            res = self._embedding_sync_service.sync(model_version=self._model_version)
            self._recognition_service.reload_embeddings()
            meta_degraded = False
            meta_err: Optional[str] = None
            if self._student_metadata_sync_service is not None:
                try:
                    self._student_metadata_sync_service.sync()
                except StudentSyncNetworkError as exc:
                    meta_degraded = True
                    meta_err = str(exc)
            with self._state_lock:
                self._server_authorized = not meta_degraded
                self._offline_mode = False
                self._last_error = meta_err
                self._metadata_degraded = meta_degraded
                if not meta_degraded:
                    self._initial_sync_complete = True
            return res
        except (SyncAuthenticationError, StudentSyncAuthenticationError, DeviceNotReadyError) as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc
        except SyncNetworkError as exc:
            with self._state_lock:
                self._server_authorized = False
                self._offline_mode = self._ready
                self._last_error = str(exc)
            raise CoordinatorNetworkError(str(exc)) from exc

    def sync_student_metadata(self) -> dict[str, Any]:
        if self._student_metadata_sync_service is None:
            return {"mode": "disabled", "changes_applied": 0}
        try:
            res = self._student_metadata_sync_service.sync()
            with self._state_lock:
                self._metadata_degraded = False
                self._last_error = None
                if self._has_trustworthy_offline_state(self._local_db.load_device_config()):
                    self._initial_sync_complete = True
            return res
        except StudentSyncAuthenticationError as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc
        except StudentSyncNetworkError as exc:
            with self._state_lock:
                self._metadata_degraded = True
                self._last_error = str(exc)
            raise CoordinatorNetworkError(str(exc)) from exc

    def lookup_student_metadata(self, student_id: int) -> dict[str, Any]:
        with self._state_lock:
            degraded = self._metadata_degraded
        meta = None if degraded else self._local_db.get_student_metadata(student_id)
        if meta is None:
            return {
                "student_id": student_id,
                "student_name": f"Student #{student_id}",
                "roll_number": None,
                "class_name": None,
                "section_name": None,
                "student_status": None,
                "metadata_available": False,
            }
        return {
            "student_id": meta["student_id"],
            "student_name": meta["student_name"],
            "roll_number": meta["roll_number"],
            "class_name": meta["class_name"],
            "section_name": meta["section_name"],
            "student_status": meta["student_status"],
            "metadata_available": True,
        }

    def upload_pending_attendance(self, batch_size: int = 100) -> dict[str, int]:
        try:
            res = self._attendance_sync_service.sync_pending_attendance(batch_size=batch_size)
            with self._state_lock:
                self._server_authorized = True
                self._offline_mode = False
                self._last_error = None
            return res
        except AttendanceAuthenticationError as exc:
            reason = _classify_security_reason(exc)
            self._invalidate_for_security(reason, str(exc))
            raise CoordinatorSecurityError(reason, str(exc)) from exc
        except AttendanceNetworkError as exc:
            with self._state_lock:
                self._server_authorized = False
                self._offline_mode = self._ready
                self._last_error = str(exc)
            raise CoordinatorNetworkError(str(exc)) from exc

    def _enforce_runtime_freshness(self) -> None:
        """Re-evaluate authorization, embedding, and metadata freshness during active sessions."""
        with self._state_lock:
            if not self._ready or self._block_reason is not None:
                raise CoordinatorNotReadyError(
                    f"Coordinator is not ready (block_reason={self._block_reason!r})"
                )
            server_authorized = self._server_authorized

        config = self._local_db.load_device_config()
        now_utc = self._utc_clock().astimezone(timezone.utc)
        policy = self._evaluate_offline_policy(config, now_utc)
        if not policy["allowed"]:
            reason = policy["block_reason"] or "OFFLINE_AUTH_EXPIRED"
            detail = policy["block_detail"] or "Offline authorization or embedding cache has expired"
            self._invalidate_for_security(reason, detail)
            raise CoordinatorSecurityError(reason, detail)

        if not server_authorized and not policy["metadata_fresh"]:
            with self._state_lock:
                self._metadata_degraded = True

    def capture_and_recognize(self) -> CoordinatorRecognitionResult:
        self._enforce_runtime_freshness()

        if not self._camera_service.is_opened():
            self._camera_service.open()

        capture = self._camera_service.read_single_face_encoding()
        if capture.status in ("NO_FACE", "MULTIPLE_FACES"):
            return CoordinatorRecognitionResult(
                capture_status=capture.status,
                recognized=False,
                enqueued=False,
                cooldown_active=False,
                student_id=None,
                distance=None,
                client_event_id=None,
                message=capture.message,
            )

        assert capture.embedding is not None
        self._enforce_runtime_freshness()
        rec = self._recognition_service.recognize_and_enqueue(capture.embedding)
        meta: dict[str, Any] = {
            "student_name": None,
            "roll_number": None,
            "class_name": None,
            "section_name": None,
            "student_status": None,
            "metadata_available": False,
        }
        if rec.recognized and rec.student_id is not None:
            meta = self.lookup_student_metadata(rec.student_id)

        return CoordinatorRecognitionResult(
            capture_status="OK",
            recognized=rec.recognized,
            enqueued=rec.enqueued,
            cooldown_active=rec.cooldown_active,
            student_id=rec.student_id,
            distance=rec.distance,
            client_event_id=rec.client_event_id,
            message=rec.message,
            student_name=meta["student_name"],
            roll_number=meta["roll_number"],
            class_name=meta["class_name"],
            section_name=meta["section_name"],
            student_status=meta["student_status"],
            metadata_available=meta["metadata_available"],
        )

    def get_status(self) -> CoordinatorStatus:
        config = self._local_db.load_device_config()
        emb_status = self._embedding_sync_service.get_sync_status(self._model_version)
        att_status = self._attendance_sync_service.get_attendance_sync_status()
        meta_state = self._local_db.get_student_sync_state()
        emb_state = self._local_db.get_sync_state(self._model_version)
        rec_state = (
            self._reconciliation_service.get_reconciliation_status()
            if self._reconciliation_service is not None
            else self._build_reconciliation_status_from_db()
        )
        now_utc = self._utc_clock().astimezone(timezone.utc)
        policy = self._evaluate_offline_policy(config, now_utc)
        emb_avail = emb_state is not None and not bool(emb_state.get("snapshot_in_progress"))
        meta_avail = (
            meta_state is not None
            and not bool(meta_state.get("snapshot_in_progress"))
            and bool(policy["metadata_fresh"])
        )
        with self._state_lock:
            if self._local_db.sync_gate.is_transition_active:
                sync_state = "WAITING"
            elif self._sync_running or self.has_active_sync():
                sync_state = "RUNNING"
            elif self._block_reason is not None:
                sync_state = "BLOCKED"
            elif self._last_error:
                sync_state = "ERROR"
            else:
                sync_state = "IDLE"

            return CoordinatorStatus(
                ready=self._ready,
                server_authorized=self._server_authorized,
                offline_mode=self._offline_mode,
                block_reason=self._block_reason,
                device_status=config.get("device_status") if config else None,
                cached_embeddings=self._recognition_service.cached_count,
                last_cursor=emb_status["last_cursor"],
                last_sync_at=emb_status["last_sync_at"],
                pending_attendance=att_status["pending"],
                synced_attendance=att_status["synced"],
                terminal_rejected_attendance=att_status["terminal_rejected"],
                camera_opened=self._camera_service.is_opened(),
                last_error=self._last_error,
                initial_sync_complete=self._initial_sync_complete,
                embedding_cache_available=emb_avail,
                metadata_cache_available=meta_avail,
                metadata_cursor=int(meta_state["last_cursor"]) if meta_state is not None else 0,
                metadata_last_sync_at=meta_state.get("updated_at") if meta_state is not None else None,
                metadata_degraded=self._metadata_degraded,
                last_embedding_sync_at=self._last_embedding_sync_at or emb_status["last_sync_at"],
                last_metadata_sync_at=self._last_metadata_sync_at
                or (meta_state.get("updated_at") if meta_state is not None else None),
                last_attendance_upload_at=self._last_attendance_upload_at,
                sync_state=sync_state,
                last_authorized_at=config.get("last_authorized_at") if config else None,
                offline_auth_expires_at=policy["auth_expires_at"],
                auth_fresh=bool(policy["auth_fresh"]),
                embedding_fresh=bool(policy["embedding_fresh"]),
                metadata_fresh=bool(policy["metadata_fresh"]),
                reconciliation_active=bool(rec_state["active"]),
                reconciliation_in_progress=bool(rec_state["in_progress"]),
                reconciliation_generation=rec_state["recovery_generation"],
                reconciliation_completed=bool(rec_state["completed"]),
                reconciliation_events_checked=int(rec_state["events_checked"]),
                reconciliation_events_restored=int(rec_state["events_restored"]),
                reconciliation_events_already_present=int(rec_state["events_already_present"]),
                reconciliation_events_admin_review=int(rec_state["events_admin_review"]),
                reconciliation_last_error=rec_state["last_error"],
            )

    def _build_reconciliation_status_from_db(self) -> dict[str, Any]:
        state = self._local_db.get_reconciliation_state()
        if state is None:
            return {
                "in_progress": False,
                "active": False,
                "recovery_generation": None,
                "completed": False,
                "events_checked": 0,
                "events_restored": 0,
                "events_already_present": 0,
                "events_admin_review": 0,
                "last_error": None,
            }
        has_gen = bool(state.get("active_recovery_generation"))
        completed = bool(state.get("completed"))
        return {
            "in_progress": False,
            "active": has_gen and not completed,
            "recovery_generation": state.get("active_recovery_generation"),
            "completed": completed,
            "events_checked": int(state.get("events_checked") or 0),
            "events_restored": int(state.get("events_restored") or 0),
            "events_already_present": int(state.get("events_already_present") or 0),
            "events_admin_review": int(state.get("events_admin_review") or 0),
            "last_error": state.get("last_error"),
        }

    def has_active_sync(self) -> bool:
        """Return True if any embedding, student metadata, or attendance sync lock is held."""
        emb_locked = bool(
            getattr(self._embedding_sync_service, "_sync_lock", None) is not None
            and self._embedding_sync_service._sync_lock.locked()
        )
        meta_locked = bool(
            getattr(self._student_metadata_sync_service, "_sync_lock", None) is not None
            and self._student_metadata_sync_service._sync_lock.locked()
        )
        att_locked = bool(
            getattr(self._attendance_sync_service, "_upload_lock", None) is not None
            and self._attendance_sync_service._upload_lock.locked()
        )
        rec_locked = bool(
            getattr(self._reconciliation_service, "_reconcile_lock", None) is not None
            and self._reconciliation_service._reconcile_lock.locked()
        )
        return emb_locked or meta_locked or att_locked or rec_locked

    def invalidate_for_identity_change(self) -> None:
        """Clear in-memory recognition cache, device JWT, and readiness after identity change."""
        with self._state_lock:
            self._identity_generation += 1
            self._ready = False
            self._server_authorized = False
            self._offline_mode = False
            self._initial_sync_complete = False
            self._metadata_degraded = False
            self._block_reason = None
            self._last_error = None
            self._last_embedding_sync_at = None
            self._last_metadata_sync_at = None
            self._last_attendance_upload_at = None
        self._recognition_service.clear_cache()
        self._auth_service.clear_token()
        self._camera_service.release()

    def run_periodic_sync(self, *, batch_size: int = 100) -> dict[str, Any]:
        """Run one periodic sync cycle (auth -> embeddings -> metadata -> attendance) via SyncTransitionGate."""
        with self._local_db.sync_gate.sync_session():
            with self._state_lock:
                start_generation = self._identity_generation
                block_reason = self._block_reason
                self._sync_running = True

            try:
                config = self._local_db.load_device_config()
                if config is None:
                    return {"status": "skipped", "reason": "NOT_ENROLLED"}

                dev_status = config.get("device_status")
                if dev_status in ("SUSPENDED", "REVOKED") or block_reason in (
                    "DEVICE_SUSPENDED",
                    "DEVICE_REVOKED",
                    "INSTITUTE_NOT_APPROVED",
                    "AUTH_INVALID",
                ):
                    reason = block_reason or f"DEVICE_{dev_status}"
                    return {"status": "skipped", "reason": reason}

                start_identity = self._config_identity(config)
                if start_identity is None:
                    return {"status": "skipped", "reason": "INVALID_CONFIG"}

                try:
                    self._auth_service.get_valid_token()
                    me = self._auth_service.verify_device_session()
                    if me.get("status") != "ACTIVE":
                        reason = (
                            f"DEVICE_{me.get('status')}"
                            if me.get("status") in ("SUSPENDED", "REVOKED")
                            else "DEVICE_NOT_ACTIVE"
                        )
                        detail = f"Device status is {me.get('status')!r}"
                        self._invalidate_for_security(reason, detail)
                        raise CoordinatorSecurityError(reason, detail)

                    emb_res = self._embedding_sync_service.sync(model_version=self._model_version)
                    self._recognition_service.reload_embeddings()
                    emb_ts = datetime.now(timezone.utc).isoformat()
                    with self._state_lock:
                        self._last_embedding_sync_at = emb_ts

                    meta_res: Optional[dict[str, Any]] = None
                    meta_degraded = False
                    meta_err: Optional[str] = None
                    if self._student_metadata_sync_service is not None:
                        try:
                            meta_res = self._student_metadata_sync_service.sync()
                            meta_ts = datetime.now(timezone.utc).isoformat()
                            with self._state_lock:
                                self._last_metadata_sync_at = meta_ts
                        except StudentSyncNetworkError as exc:
                            meta_degraded = True
                            meta_err = str(exc)

                    att_res = self._attendance_sync_service.sync_pending_attendance(batch_size=batch_size)
                    att_ts = datetime.now(timezone.utc).isoformat()
                    with self._state_lock:
                        self._last_attendance_upload_at = att_ts

                    rec_res: Optional[dict[str, Any]] = None
                    if self._reconciliation_service is not None and me.get("recovery_status") == "active":
                        try:
                            rec_res = self._reconciliation_service.reconcile_from_device_me(
                                me, batch_size=batch_size
                            )
                        except ReconciliationError as rec_exc:
                            logger.warning("Attendance reconciliation deferred during periodic sync: %s", rec_exc)

                    self._ensure_same_identity_generation(start_generation, start_identity)
                    with self._state_lock:
                        self._ready = True
                        self._server_authorized = not meta_degraded
                        self._offline_mode = False
                        self._block_reason = None
                        self._last_error = meta_err
                        self._metadata_degraded = meta_degraded
                        if not meta_degraded:
                            self._initial_sync_complete = True

                    return {
                        "status": "ok",
                        "embeddings": emb_res,
                        "metadata": meta_res,
                        "attendance": att_res,
                        "reconciliation": rec_res,
                    }

                except (
                    DeviceNetworkError,
                    SyncNetworkError,
                    AttendanceNetworkError,
                    AttendanceRetryableServerError,
                ) as exc:
                    latest_cfg = self._local_db.load_device_config()
                    now_utc = self._utc_clock().astimezone(timezone.utc)
                    policy = self._evaluate_offline_policy(latest_cfg, now_utc)
                    if not policy["allowed"]:
                        reason = policy["block_reason"] or "OFFLINE_AUTH_EXPIRED"
                        detail = policy["block_detail"] or str(exc)
                        self._invalidate_for_security(reason, detail)
                        raise CoordinatorSecurityError(reason, detail) from exc
                    with self._state_lock:
                        self._server_authorized = False
                        self._offline_mode = self._ready
                        self._metadata_degraded = not bool(policy["metadata_fresh"])
                        self._last_error = str(exc)
                    raise CoordinatorNetworkError(str(exc)) from exc

                except (
                    DeviceInvalidCredentialsError,
                    DeviceAccessDeniedError,
                    DeviceConfigMissingError,
                    DeviceSecretMissingError,
                    DeviceAuthError,
                    SyncAuthenticationError,
                    StudentSyncAuthenticationError,
                    AttendanceAuthenticationError,
                    DeviceNotReadyError,
                ) as exc:
                    reason = _classify_security_reason(exc)
                    self._invalidate_for_security(reason, str(exc))
                    raise CoordinatorSecurityError(reason, str(exc)) from exc
            finally:
                with self._state_lock:
                    self._sync_running = False

    def shutdown(self) -> None:
        with self._state_lock:
            self._ready = False
        self._camera_service.release()
