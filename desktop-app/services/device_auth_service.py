import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol

import requests
from config import BASE_URL
from services.credential_store import CredentialStore
from services.local_db import LocalDatabase

logger = logging.getLogger(__name__)

_REFRESH_WINDOW_SECONDS = 60.0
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


class DeviceAuthError(Exception):
    """Base exception for desktop device authentication errors."""


class DeviceConfigMissingError(DeviceAuthError):
    """Raised when local device configuration is not initialized."""


class DeviceSecretMissingError(DeviceAuthError):
    """Raised when the device secret is missing from the OS credential store."""


class DeviceNetworkError(DeviceAuthError):
    """Raised on transient network failures during device authentication."""


class DeviceInvalidCredentialsError(DeviceAuthError):
    """Raised on HTTP 401 invalid/expired/revoked device credentials."""


class DeviceAccessDeniedError(DeviceAuthError):
    """Raised on HTTP 403 (device suspended/revoked or institute not approved)."""


class DeviceUnexpectedResponseError(DeviceAuthError):
    """Raised when the backend returns an unexpected or malformed response."""


def _extract_error_detail(response: Any) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    except Exception:
        pass
    return f"HTTP {getattr(response, 'status_code', 'unknown')}"


def _infer_denied_status(detail: str) -> str:
    lowered = detail.lower()
    if "revoked" in lowered:
        return "REVOKED"
    if "suspended" in lowered:
        return "SUSPENDED"
    return "SUSPENDED"


def _default_utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DeviceAuthService:
    """Manages device JWT exchange and session verification independently of human Session."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        credential_store: CredentialStore,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        clock: Callable[[], float] = time.monotonic,
        utc_clock: Callable[[], datetime] = _default_utc_now,
        timeout: float = 15.0,
    ) -> None:
        self._local_db = local_db
        self._credential_store = credential_store
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._clock = clock
        self._utc_clock = utc_clock
        self._timeout = timeout

        # Memory-only device JWT state (never persisted to SQLite, files, logs, or keyring).
        self._access_token: Optional[str] = None
        self._token_expires_at: Optional[float] = None
        self._token_identity: Optional[tuple[int, str, str]] = None

    def clear_token(self) -> None:
        """Clear the in-memory device JWT."""
        self._access_token = None
        self._token_expires_at = None
        self._token_identity = None

    def _has_valid_cached_token(self) -> bool:
        if self._access_token is None or self._token_expires_at is None:
            return False
        return (self._clock() + _REFRESH_WINDOW_SECONDS) < self._token_expires_at

    def get_valid_token(self) -> str:
        config = self._local_db.load_device_config()
        if config is None:
            raise DeviceConfigMissingError("Local device configuration is missing")

        institute_slug = config["institute_slug"]
        device_identifier = config["device_identifier"]
        expected_device_id = config["device_id"]
        expected_institute_id = config["institute_id"]
        current_identity = (
            int(expected_institute_id),
            str(institute_slug),
            str(device_identifier),
        )
        if self._token_identity is not None and self._token_identity != current_identity:
            self.clear_token()

        device_secret = self._credential_store.get_device_secret(
            institute_slug, device_identifier
        )
        if not device_secret or not device_secret.strip():
            raise DeviceSecretMissingError(
                "Device secret is missing from the credential store"
            )

        if self._has_valid_cached_token():
            assert self._access_token is not None
            return self._access_token

        url = f"{self._base_url}/device/auth/token"
        payload = {
            "institute_slug": institute_slug,
            "device_identifier": device_identifier,
            "device_secret": device_secret,
        }

        try:
            response = self._transport.request(
                "POST",
                url,
                json=payload,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise DeviceNetworkError(
                f"Network error during device token exchange: {exc}"
            ) from exc

        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            self.clear_token()
            raise DeviceInvalidCredentialsError(_extract_error_detail(response))
        if status_code == 403:
            detail = _extract_error_detail(response)
            self.clear_token()
            self._local_db.update_device_status(_infer_denied_status(detail))
            raise DeviceAccessDeniedError(detail)
        if status_code != 200:
            raise DeviceUnexpectedResponseError(
                f"Unexpected device token response status: {status_code}"
            )

        try:
            data = response.json()
        except Exception as exc:
            raise DeviceUnexpectedResponseError(
                "Device token response is not valid JSON"
            ) from exc

        if not isinstance(data, dict):
            raise DeviceUnexpectedResponseError("Device token response must be a JSON object")

        access_token = data.get("access_token")
        token_type = data.get("token_type")
        expires_in = data.get("expires_in")
        device_id = data.get("device_id")
        institute_id = data.get("institute_id")

        if not isinstance(access_token, str) or not access_token.strip():
            raise DeviceUnexpectedResponseError("Missing or invalid 'access_token'")
        if token_type != "bearer":
            raise DeviceUnexpectedResponseError("Unexpected 'token_type' in response")
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
            raise DeviceUnexpectedResponseError("Invalid 'expires_in' in response")
        if device_id != expected_device_id or institute_id != expected_institute_id:
            raise DeviceUnexpectedResponseError(
                "Device token response identity does not match local device_config"
            )

        self._access_token = access_token
        self._token_expires_at = self._clock() + float(expires_in)
        self._token_identity = current_identity
        logger.info(
            "Obtained in-memory device JWT for device_id=%s institute_id=%s",
            device_id,
            institute_id,
        )
        return self._access_token

    def verify_device_session(self) -> dict[str, Any]:
        config = self._local_db.load_device_config()
        if config is None:
            raise DeviceConfigMissingError("Local device configuration is missing")

        token = self.get_valid_token()
        url = f"{self._base_url}/device/me"
        headers = {"Authorization": f"Bearer {token}"}

        try:
            response = self._transport.request(
                "GET",
                url,
                headers=headers,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise DeviceNetworkError(
                f"Network error during device session verification: {exc}"
            ) from exc

        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            self.clear_token()
            raise DeviceInvalidCredentialsError(_extract_error_detail(response))
        if status_code == 403:
            detail = _extract_error_detail(response)
            self.clear_token()
            self._local_db.update_device_status(_infer_denied_status(detail))
            raise DeviceAccessDeniedError(detail)
        if status_code != 200:
            raise DeviceUnexpectedResponseError(
                f"Unexpected /device/me response status: {status_code}"
            )

        try:
            data = response.json()
        except Exception as exc:
            raise DeviceUnexpectedResponseError(
                "/device/me response is not valid JSON"
            ) from exc

        if not isinstance(data, dict):
            raise DeviceUnexpectedResponseError("/device/me response must be a JSON object")

        device_id = data.get("device_id")
        institute_id = data.get("institute_id")
        device_identifier = data.get("device_identifier")
        device_status = data.get("status")
        credential_version = data.get("credential_version")

        if (
            device_id != config["device_id"]
            or institute_id != config["institute_id"]
            or device_identifier != config["device_identifier"]
        ):
            raise DeviceUnexpectedResponseError(
                "/device/me identity does not match local device_config"
            )
        if device_status not in _VALID_DEVICE_STATUSES:
            raise DeviceUnexpectedResponseError("Invalid 'status' in /device/me response")
        if (
            isinstance(credential_version, bool)
            or not isinstance(credential_version, int)
            or credential_version <= 0
        ):
            raise DeviceUnexpectedResponseError(
                "Invalid 'credential_version' in /device/me response"
            )

        self._local_db.update_device_status(device_status, last_sync_at=None)
        if device_status == "ACTIVE":
            self._local_db.record_device_authorization(
                authorized_at_utc=self._utc_clock().astimezone(timezone.utc).isoformat(),
                reset_high_watermark=True,
            )
        logger.info(
            "Verified device session for device_id=%s status=%s credential_version=%s",
            device_id,
            device_status,
            credential_version,
        )
        return data
