import logging
from typing import Any, Optional

import requests
from api.auth_api import HttpTransport, RequestsTransport
from config import BASE_URL
from core.session import Session

logger = logging.getLogger(__name__)


class HumanApiError(Exception):
    """Base error for human-authenticated desktop API clients."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class HumanAuthRequiredError(HumanApiError):
    """Raised when human Session is missing or expired (HTTP 401)."""


class HumanForbiddenError(HumanApiError):
    """Raised on HTTP 403 insufficient role or tenant authorization."""


class HumanNotFoundError(HumanApiError):
    """Raised on HTTP 404 resource not found."""


class HumanConflictError(HumanApiError):
    """Raised on HTTP 409 duplicate roll number or state conflict."""


class HumanValidationError(HumanApiError):
    """Raised on HTTP 400 or 422 validation failure."""


class HumanNetworkError(HumanApiError):
    """Raised on network/timeout failure."""


def _extract_detail(response: Any) -> str:
    try:
        data = response.json()
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, str):
                return detail
            if isinstance(detail, list) and detail:
                first = detail[0]
                if isinstance(first, dict) and isinstance(first.get("msg"), str):
                    return first["msg"]
    except Exception:
        pass
    return f"HTTP {getattr(response, 'status_code', 'unknown')}"


class StudentsAPI:
    """Human-authenticated client for classes, sections, students, and face registration."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        session_cls: type[Session] = Session,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._session = session_cls
        self._timeout = timeout

    def _require_headers(self) -> dict[str, str]:
        token = self._session.token
        if not isinstance(token, str) or not token.strip():
            raise HumanAuthRequiredError("Human administrator login is required", status_code=401)
        return {"Authorization": f"Bearer {token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        headers = self._require_headers()
        url = f"{self._base_url}{path}"
        try:
            req_kwargs: dict[str, Any] = {
                "json": json_body,
                "headers": headers,
                "params": params,
                "timeout": self._timeout,
            }
            if files is not None:
                req_kwargs["files"] = files
            response = self._transport.request(method, url, **req_kwargs)
        except requests.RequestException as exc:
            raise HumanNetworkError(f"Network error calling {path}: {exc}") from exc

        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            self._session.clear()
            raise HumanAuthRequiredError(_extract_detail(response), status_code=401)
        if status_code == 403:
            raise HumanForbiddenError(_extract_detail(response), status_code=403)
        if status_code == 404:
            raise HumanNotFoundError(_extract_detail(response), status_code=404)
        if status_code == 409:
            raise HumanConflictError(_extract_detail(response), status_code=409)
        if status_code in (400, 422):
            raise HumanValidationError(_extract_detail(response), status_code=status_code)
        if status_code not in (200, 201):
            raise HumanApiError(
                f"Unexpected response from {path}: {_extract_detail(response)}",
                status_code=status_code,
            )

        try:
            return response.json()
        except Exception as exc:
            raise HumanApiError(f"Invalid JSON response from {path}") from exc

    # ── Classes & Sections ─────────────────────────────────────────────────────

    def list_classes(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/classes")
        if not isinstance(data, list):
            raise HumanApiError("Expected list response from /classes")
        return data

    def list_sections(self, *, class_id: Optional[int] = None) -> list[dict[str, Any]]:
        params = {"class_id": int(class_id)} if class_id is not None else None
        data = self._request("GET", "/sections", params=params)
        if not isinstance(data, list):
            raise HumanApiError("Expected list response from /sections")
        return data

    # ── Students CRUD ──────────────────────────────────────────────────────────

    def create_student(
        self,
        *,
        roll_number: str,
        name: str,
        class_id: int,
        section_id: int,
        parent_name: Optional[str] = None,
        parent_phone: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "roll_number": roll_number.strip(),
            "name": name.strip(),
            "class_id": int(class_id),
            "section_id": int(section_id),
        }
        if parent_name is not None and parent_name.strip():
            payload["parent_name"] = parent_name.strip()
        if parent_phone is not None and parent_phone.strip():
            payload["parent_phone"] = parent_phone.strip()
        return self._request("POST", "/students", json_body=payload)

    def list_students(
        self,
        *,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"page": max(1, int(page)), "limit": max(1, min(100, int(limit)))}
        if search is not None and search.strip():
            params["search"] = search.strip()
        data = self._request("GET", "/students", params=params)
        if not isinstance(data, list):
            raise HumanApiError("Expected list response from /students")
        return data

    def get_student(self, student_id: int) -> dict[str, Any]:
        return self._request("GET", f"/students/{int(student_id)}")

    def update_student(
        self,
        student_id: int,
        *,
        roll_number: str,
        name: str,
        class_id: int,
        section_id: int,
        parent_name: Optional[str] = None,
        parent_phone: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "roll_number": roll_number.strip(),
            "name": name.strip(),
            "class_id": int(class_id),
            "section_id": int(section_id),
            "parent_name": parent_name.strip() if isinstance(parent_name, str) and parent_name.strip() else None,
            "parent_phone": parent_phone.strip() if isinstance(parent_phone, str) and parent_phone.strip() else None,
        }
        return self._request("PUT", f"/students/{int(student_id)}", json_body=payload)

    def deactivate_student(self, student_id: int) -> dict[str, Any]:
        return self._request("DELETE", f"/students/{int(student_id)}")

    # ── Face Registration ──────────────────────────────────────────────────────

    def get_face_status(self, student_id: int) -> dict[str, Any]:
        return self._request("GET", f"/face/student/{int(student_id)}")

    def register_face(
        self,
        *,
        student_id: int,
        embedding: str,
        image_count: int = 5,
        model_version: str = "dlib-128d",
    ) -> dict[str, Any]:
        payload = {
            "student_id": int(student_id),
            "embedding": embedding,
            "image_count": int(image_count),
            "model_version": model_version,
        }
        return self._request("POST", "/face/register", json_body=payload)

    def update_face(
        self,
        student_id: int,
        *,
        embedding: str,
        image_count: int = 5,
        model_version: str = "dlib-128d",
    ) -> dict[str, Any]:
        payload = {
            "student_id": int(student_id),
            "embedding": embedding,
            "image_count": int(image_count),
            "model_version": model_version,
        }
        return self._request("PUT", f"/face/student/{int(student_id)}", json_body=payload)

    def upload_face_photo(self, student_id: int, jpeg_bytes: bytes) -> dict[str, Any]:
        if not isinstance(jpeg_bytes, (bytes, bytearray)) or not jpeg_bytes:
            raise ValueError("jpeg_bytes must be a non-empty bytes payload")
        files = {
            "file": ("image_1.jpg", bytes(jpeg_bytes), "image/jpeg"),
        }
        return self._request(
            "POST",
            f"/face/student/{int(student_id)}/photo",
            files=files,
        )
