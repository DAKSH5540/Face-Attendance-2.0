import base64
import secrets
from abc import ABC, abstractmethod
from typing import Optional

import keyring
from keyring.errors import KeyringError, NoKeyringError

SERVICE_NAME = "face-attendance-desktop"


class CredentialStoreError(RuntimeError):
    """Raised when the OS credential store fails or is unavailable."""


class CredentialStoreUnavailableError(CredentialStoreError):
    """Raised when no secure OS keyring backend is available."""


def _account_key(institute_slug: str, device_identifier: str, kind: str) -> str:
    slug = institute_slug.strip()
    dev = device_identifier.strip()
    if not slug or not dev:
        raise ValueError("institute_slug and device_identifier must not be empty")
    return f"{slug}:{dev}:{kind}"


class CredentialStore(ABC):
    """Abstract interface for secure OS-backed device credential and key storage."""

    @abstractmethod
    def set_device_secret(
        self, institute_slug: str, device_identifier: str, secret: str
    ) -> None: ...

    @abstractmethod
    def get_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[str]: ...

    @abstractmethod
    def delete_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> None: ...

    @abstractmethod
    def get_or_create_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> bytes: ...

    @abstractmethod
    def get_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[bytes]: ...

    @abstractmethod
    def delete_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> None: ...

    def clear_device_credentials(
        self, institute_slug: str, device_identifier: str
    ) -> None:
        self.delete_device_secret(institute_slug, device_identifier)
        self.delete_db_key(institute_slug, device_identifier)


class OSCredentialStore(CredentialStore):
    """macOS Keychain / Windows Credential Manager store via Python keyring."""

    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        self.service_name = service_name
        self._ensure_backend_available()

    @staticmethod
    def _ensure_backend_available() -> None:
        try:
            backend = keyring.get_keyring()
        except Exception as exc:
            raise CredentialStoreUnavailableError(
                f"Failed to initialize OS keyring backend: {exc}"
            ) from exc

        backend_name = type(backend).__name__.lower()
        if "fail" in backend_name or "null" in backend_name:
            raise CredentialStoreUnavailableError(
                f"No secure OS credential backend available (got {type(backend).__name__})."
            )

    def _set(self, account: str, value: str) -> None:
        try:
            keyring.set_password(self.service_name, account, value)
        except (NoKeyringError, KeyringError) as exc:
            raise CredentialStoreError(f"Unable to store credential: {exc}") from exc

    def _get(self, account: str) -> Optional[str]:
        try:
            return keyring.get_password(self.service_name, account)
        except (NoKeyringError, KeyringError) as exc:
            raise CredentialStoreError(f"Unable to read credential: {exc}") from exc

    def _delete(self, account: str) -> None:
        try:
            existing = keyring.get_password(self.service_name, account)
            if existing is not None:
                keyring.delete_password(self.service_name, account)
        except (NoKeyringError, KeyringError) as exc:
            raise CredentialStoreError(f"Unable to delete credential: {exc}") from exc

    def set_device_secret(
        self, institute_slug: str, device_identifier: str, secret: str
    ) -> None:
        if not secret or not secret.strip():
            raise ValueError("device_secret must not be empty")
        self._set(
            _account_key(institute_slug, device_identifier, "device_secret"),
            secret,
        )

    def get_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[str]:
        return self._get(
            _account_key(institute_slug, device_identifier, "device_secret")
        )

    def delete_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> None:
        self._delete(_account_key(institute_slug, device_identifier, "device_secret"))

    def get_or_create_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> bytes:
        existing = self.get_db_key(institute_slug, device_identifier)
        if existing is not None:
            return existing
        raw_key = secrets.token_bytes(32)
        encoded = base64.urlsafe_b64encode(raw_key).decode("ascii")
        self._set(_account_key(institute_slug, device_identifier, "db_key"), encoded)
        return raw_key

    def get_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[bytes]:
        encoded = self._get(_account_key(institute_slug, device_identifier, "db_key"))
        if encoded is None:
            return None
        key = base64.urlsafe_b64decode(encoded.encode("ascii"))
        if len(key) != 32:
            raise CredentialStoreError("Stored local database key has invalid length")
        return key

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._delete(_account_key(institute_slug, device_identifier, "db_key"))


class MockCredentialStore(CredentialStore):
    """In-memory credential store for automated tests (never touches OS keyring)."""

    def __init__(self, available: bool = True) -> None:
        self._available = available
        self._data: dict[str, str] = {}

    def _check(self) -> None:
        if not self._available:
            raise CredentialStoreUnavailableError("Mock credential store unavailable")

    def set_device_secret(
        self, institute_slug: str, device_identifier: str, secret: str
    ) -> None:
        self._check()
        if not secret or not secret.strip():
            raise ValueError("device_secret must not be empty")
        self._data[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[str]:
        self._check()
        return self._data.get(
            _account_key(institute_slug, device_identifier, "device_secret")
        )

    def delete_device_secret(
        self, institute_slug: str, device_identifier: str
    ) -> None:
        self._check()
        self._data.pop(
            _account_key(institute_slug, device_identifier, "device_secret"), None
        )

    def get_or_create_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> bytes:
        self._check()
        existing = self.get_db_key(institute_slug, device_identifier)
        if existing is not None:
            return existing
        raw_key = secrets.token_bytes(32)
        self._data[_account_key(institute_slug, device_identifier, "db_key")] = (
            base64.urlsafe_b64encode(raw_key).decode("ascii")
        )
        return raw_key

    def get_db_key(
        self, institute_slug: str, device_identifier: str
    ) -> Optional[bytes]:
        self._check()
        encoded = self._data.get(
            _account_key(institute_slug, device_identifier, "db_key")
        )
        if encoded is None:
            return None
        key = base64.urlsafe_b64decode(encoded.encode("ascii"))
        if len(key) != 32:
            raise CredentialStoreError("Stored local database key has invalid length")
        return key

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._check()
        self._data.pop(_account_key(institute_slug, device_identifier, "db_key"), None)
