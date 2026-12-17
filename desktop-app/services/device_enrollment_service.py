import logging
from typing import Any, Optional, Protocol

import requests
from config import BASE_URL
from services.credential_store import CredentialStore
from services.local_db import LocalDatabase
from services.sync_gate import SyncTransitionGate, TransitionConflictError

logger = logging.getLogger(__name__)

DEFAULT_MODEL_VERSION = "dlib-128d"
_VALID_DEVICE_STATUSES = ("PENDING", "ACTIVE", "SUSPENDED", "REVOKED")


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Any: ...


class RequestsTransport:
    """Default HTTP transport backed by python-requests."""

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> requests.Response:
        return requests.request(
            method=method,
            url=url,
            json=json,
            headers=headers,
            timeout=timeout,
        )


class DeviceEnrollmentError(Exception):
    """Base exception for desktop device enrollment errors."""


class DeviceEnrollmentSyncInProgressError(DeviceEnrollmentError):
    """Raised when enrollment/re-enrollment is attempted during active synchronization."""


class DeviceEnrollmentNetworkError(DeviceEnrollmentError):
    """Raised when the enrollment request fails due to a network error."""


class DeviceEnrollmentConflictError(DeviceEnrollmentError):
    """Raised when enrollment fails with HTTP 409 (duplicate device or used code)."""


class DeviceEnrollmentRejectedError(DeviceEnrollmentError):
    """Raised when enrollment is rejected by the backend (400/403/404/422/429)."""


class DeviceEnrollmentResponseError(DeviceEnrollmentError):
    """Raised when the backend returns an unexpected or malformed enrollment response."""


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _extract_error_detail(response: Any) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    except Exception:
        pass
    return f"HTTP {getattr(response, 'status_code', 'unknown')}"


class DeviceEnrollmentService:
    """Handles public device enrollment and post-approval secret provisioning."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        credential_store: CredentialStore,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        timeout: float = 15.0,
        auth_service: Optional[Any] = None,
        recognition_service: Optional[Any] = None,
        coordinator: Optional[Any] = None,
        embedding_sync_service: Optional[Any] = None,
        student_metadata_sync_service: Optional[Any] = None,
        attendance_sync_service: Optional[Any] = None,
        sync_gate: Optional[SyncTransitionGate] = None,
        transition_timeout: Optional[float] = 5.0,
    ) -> None:
        self._local_db = local_db
        self._credential_store = credential_store
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._timeout = timeout
        self._auth_service = auth_service
        self._recognition_service = recognition_service
        self._coordinator = coordinator
        self._embedding_sync_service = embedding_sync_service
        self._student_metadata_sync_service = student_metadata_sync_service
        self._attendance_sync_service = attendance_sync_service
        self._sync_gate: SyncTransitionGate = sync_gate or local_db.sync_gate
        self._transition_timeout = transition_timeout

    def _ensure_no_active_sync(self) -> None:
        if self._coordinator is not None and self._coordinator.has_active_sync():
            raise DeviceEnrollmentSyncInProgressError(
                "Cannot enroll or switch device identity while synchronization is in progress."
            )
        for svc, lock_attr in (
            (self._embedding_sync_service, "_sync_lock"),
            (self._student_metadata_sync_service, "_sync_lock"),
            (self._attendance_sync_service, "_upload_lock"),
        ):
            lock = getattr(svc, lock_attr, None) if svc is not None else None
            if lock is not None and lock.locked():
                raise DeviceEnrollmentSyncInProgressError(
                    "Cannot enroll or switch device identity while synchronization is in progress."
                )

    def enroll(
        self,
        *,
        institute_slug: str,
        enrollment_code: str,
        device_identifier: str,
        device_name: str,
        timezone_name: str = "Asia/Kolkata",
    ) -> dict[str, Any]:
        slug = _require_non_empty(institute_slug, "institute_slug")
        code = _require_non_empty(enrollment_code, "enrollment_code")
        identifier = _require_non_empty(device_identifier, "device_identifier")
        name = _require_non_empty(device_name, "device_name")
        tz = _require_non_empty(timezone_name, "timezone_name")

        try:
            with self._sync_gate.transition_session(timeout=self._transition_timeout):
                return self._enroll_locked(
                    slug=slug,
                    code=code,
                    identifier=identifier,
                    name=name,
                    tz=tz,
                )
        except TransitionConflictError as exc:
            raise DeviceEnrollmentSyncInProgressError(str(exc)) from exc

    def _enroll_locked(
        self,
        *,
        slug: str,
        code: str,
        identifier: str,
        name: str,
        tz: str,
    ) -> dict[str, Any]:
        self._ensure_no_active_sync()

        url = f"{self._base_url}/devices/enroll"
        payload = {
            "enrollment_code": code,
            "device_identifier": identifier,
            "device_name": name,
        }

        try:
            response = self._transport.request(
                "POST",
                url,
                json=payload,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise DeviceEnrollmentNetworkError(
                f"Network error during device enrollment: {exc}"
            ) from exc

        status_code = getattr(response, "status_code", None)
        if status_code == 409:
            raise DeviceEnrollmentConflictError(_extract_error_detail(response))
        if status_code in (400, 403, 404, 422, 429):
            raise DeviceEnrollmentRejectedError(_extract_error_detail(response))
        if status_code not in (200, 201):
            raise DeviceEnrollmentResponseError(
                f"Unexpected enrollment status code: {status_code}"
            )

        try:
            data = response.json()
        except Exception as exc:
            raise DeviceEnrollmentResponseError(
                "Enrollment response is not valid JSON"
            ) from exc

        if not isinstance(data, dict):
            raise DeviceEnrollmentResponseError("Enrollment response must be a JSON object")

        device_id = data.get("id")
        institute_id = data.get("institute_id")
        resp_identifier = data.get("device_identifier")
        resp_name = data.get("device_name")
        resp_status = data.get("status")

        if isinstance(device_id, bool) or not isinstance(device_id, int) or device_id <= 0:
            raise DeviceEnrollmentResponseError("Invalid 'id' in enrollment response")
        if isinstance(institute_id, bool) or not isinstance(institute_id, int) or institute_id <= 0:
            raise DeviceEnrollmentResponseError("Invalid 'institute_id' in enrollment response")
        if resp_identifier != identifier:
            raise DeviceEnrollmentResponseError(
                "Mismatched 'device_identifier' in enrollment response"
            )
        if not isinstance(resp_name, str) or not resp_name.strip():
            raise DeviceEnrollmentResponseError("Invalid 'device_name' in enrollment response")
        if resp_status not in _VALID_DEVICE_STATUSES:
            raise DeviceEnrollmentResponseError("Invalid 'status' in enrollment response")

        self._local_db.save_device_config(
            institute_slug=slug,
            institute_id=institute_id,
            device_id=device_id,
            device_identifier=identifier,
            device_name=resp_name.strip(),
            timezone_name=tz,
            model_version=DEFAULT_MODEL_VERSION,
            device_status=resp_status,
            last_sync_at=None,
        )

        if self._coordinator is not None:
            self._coordinator.invalidate_for_identity_change()
        else:
            if self._recognition_service is not None:
                self._recognition_service.clear_cache()
            if self._auth_service is not None:
                self._auth_service.clear_token()

        logger.info(
            "Device enrolled locally with status=%s (device_id=%s, institute_id=%s)",
            resp_status,
            device_id,
            institute_id,
        )

        return {
            "institute_slug": slug,
            "device_id": device_id,
            "institute_id": institute_id,
            "device_identifier": identifier,
            "device_name": resp_name.strip(),
            "device_status": resp_status,
            "model_version": DEFAULT_MODEL_VERSION,
        }

    def store_provisioned_secret(
        self,
        *,
        institute_slug: str,
        device_identifier: str,
        device_secret: str,
    ) -> None:
        slug = _require_non_empty(institute_slug, "institute_slug")
        identifier = _require_non_empty(device_identifier, "device_identifier")
        if not isinstance(device_secret, str) or not device_secret.strip():
            raise ValueError("device_secret must be a non-empty string")

        self._credential_store.set_device_secret(slug, identifier, device_secret)
        logger.info(
            "Provisioned device secret in credential store for institute_slug=%s device_identifier=%s",
            slug,
            identifier,
        )
