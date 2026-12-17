from typing import Any, Optional

import requests
from api.auth_api import HttpTransport, RequestsTransport
from api.students_api import (
    HumanApiError,
    HumanAuthRequiredError,
    HumanForbiddenError,
    HumanNetworkError,
    _extract_detail,
)
from config import BASE_URL
from core.session import Session


class AttendanceAPI:
    """Human-authenticated API client for attendance history, summary, and dashboard."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._timeout = float(timeout)

    def _headers(self) -> dict[str, str]:
        if not Session.token:
            raise HumanAuthRequiredError("Admin sign-in is required.", status_code=401)
        return {"Authorization": f"Bearer {Session.token}"}

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        try:
            resp = self._transport.request(
                method,
                url,
                params=params,
                headers=self._headers(),
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise HumanNetworkError(f"Network error contacting server: {exc}") from exc

        status_code = getattr(resp, "status_code", 0)
        if status_code == 401:
            raise HumanAuthRequiredError(
                _extract_detail(resp), status_code=401
            )
        if status_code == 403:
            raise HumanForbiddenError(_extract_detail(resp), status_code=403)
        if not (200 <= status_code < 300):
            raise HumanApiError(_extract_detail(resp), status_code=status_code)

        try:
            data = resp.json()
        except Exception as exc:
            raise HumanApiError("Server returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise HumanApiError("Unexpected response format from server")
        return data

    def list_attendance(
        self,
        *,
        attendance_date: Optional[str] = None,
        class_id: Optional[int] = None,
        section_id: Optional[int] = None,
        page: int = 1,
        limit: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "limit": limit}
        if attendance_date:
            params["attendance_date"] = attendance_date
        if class_id is not None:
            params["class_id"] = int(class_id)
        if section_id is not None:
            params["section_id"] = int(section_id)
        return self._request_json("GET", "/attendance", params=params)

    def get_daily_summary(
        self,
        *,
        attendance_date: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if attendance_date:
            params["attendance_date"] = attendance_date
        return self._request_json("GET", "/attendance/summary", params=params)

    def get_dashboard(self) -> dict[str, Any]:
        return self._request_json("GET", "/dashboard")
