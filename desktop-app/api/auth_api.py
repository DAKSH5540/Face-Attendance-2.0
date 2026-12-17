import logging
from typing import Any, Optional, Protocol

import requests
from config import BASE_URL

logger = logging.getLogger(__name__)


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        json: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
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
        files: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> requests.Response:
        return requests.request(
            method=method,
            url=url,
            json=json,
            files=files,
            headers=headers,
            params=params,
            timeout=timeout,
        )


class AuthenticationError(Exception):
    """Base exception for desktop human authentication errors."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class AuthNetworkError(AuthenticationError):
    """Raised on network failures during human authentication."""


class AuthUnauthorizedError(AuthenticationError):
    """Raised on HTTP 401 invalid/expired human credentials."""


class AuthForbiddenError(AuthenticationError):
    """Raised on HTTP 403 account/institute authorization failures."""


def _extract_error_detail(response: Any) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    except Exception:
        pass
    return f"HTTP {getattr(response, 'status_code', 'unknown')}"


class AuthAPI:
    """Client for human-user FastAPI authentication endpoints."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._timeout = timeout

    @staticmethod
    def login(email: str, password: str) -> requests.Response:
        return requests.post(
            f"{BASE_URL}/auth/login",
            json={"email": email, "password": password},
            timeout=15.0,
        )

    def login_user(
        self,
        *,
        email: str,
        password: str,
        institute_id: Optional[int] = None,
        institute_slug: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"email": email, "password": password}
        if institute_id is not None:
            payload["institute_id"] = institute_id
        if institute_slug is not None:
            payload["institute_slug"] = institute_slug

        try:
            response = self._transport.request(
                "POST",
                f"{self._base_url}/auth/login",
                json=payload,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise AuthNetworkError(f"Network error during login: {exc}") from exc

        return self._parse_auth_response(response, context="login")

    def select_institute(self, *, selection_token: str, institute_id: int) -> dict[str, Any]:
        if not isinstance(selection_token, str) or not selection_token.strip():
            raise AuthUnauthorizedError("Selection token is missing", status_code=401)
        try:
            response = self._transport.request(
                "POST",
                f"{self._base_url}/auth/select-institute",
                json={"institute_id": int(institute_id)},
                headers={"Authorization": f"Bearer {selection_token}"},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise AuthNetworkError(f"Network error during institute selection: {exc}") from exc

        return self._parse_auth_response(response, context="select-institute")

    def get_me(self, *, access_token: str) -> dict[str, Any]:
        if not isinstance(access_token, str) or not access_token.strip():
            raise AuthUnauthorizedError("Access token is missing", status_code=401)
        try:
            response = self._transport.request(
                "GET",
                f"{self._base_url}/me",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise AuthNetworkError(f"Network error fetching user profile: {exc}") from exc

        return self._parse_auth_response(response, context="me")

    @staticmethod
    def _parse_auth_response(response: Any, *, context: str) -> dict[str, Any]:
        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            raise AuthUnauthorizedError(_extract_error_detail(response), status_code=401)
        if status_code == 403:
            raise AuthForbiddenError(_extract_error_detail(response), status_code=403)
        if status_code != 200:
            raise AuthenticationError(
                f"Authentication {context} failed: {_extract_error_detail(response)}",
                status_code=status_code,
            )
        try:
            data = response.json()
        except Exception as exc:
            raise AuthenticationError(f"Invalid JSON in {context} response") from exc
        if not isinstance(data, dict):
            raise AuthenticationError(f"Unexpected {context} response payload")
        return data
