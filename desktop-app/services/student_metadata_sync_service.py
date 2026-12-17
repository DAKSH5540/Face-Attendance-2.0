import logging
import sqlite3
import threading
from typing import Any, Optional, Protocol

import requests
from config import BASE_URL
from services.device_auth_service import (
    DeviceAccessDeniedError,
    DeviceAuthError,
    DeviceAuthService,
    DeviceInvalidCredentialsError,
    DeviceNetworkError,
)
from services.local_db import LocalDatabase
from services.sync_gate import SyncTransitionGate

logger = logging.getLogger(__name__)

MAX_PAGE_LIMIT = 500
DEFAULT_PAGE_LIMIT = 200
MAX_SNAPSHOT_PAGES = 10000
MAX_INCREMENTAL_PAGES = 10000


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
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
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> requests.Response:
        return requests.request(
            method=method,
            url=url,
            params=params,
            json=json,
            headers=headers,
            timeout=timeout,
        )


class StudentMetadataSyncError(Exception):
    """Base exception for desktop student metadata synchronization errors."""


class StudentSyncInProgressError(StudentMetadataSyncError):
    """Raised when a metadata sync is already running in this process."""


class StudentSyncNetworkError(StudentMetadataSyncError):
    """Raised on network or transport failure during metadata sync."""


class StudentSyncAuthenticationError(StudentMetadataSyncError):
    """Raised on 401/403 authentication or authorization failures."""


class StudentSyncInvalidResponseError(StudentMetadataSyncError):
    """Raised when the backend returns an unexpected or malformed response."""


class StudentSyncInstituteMismatchError(StudentMetadataSyncError):
    """Raised when response institute_id does not match local device_config."""


class StudentSnapshotPaginationError(StudentMetadataSyncError):
    """Raised when student metadata snapshot pagination is invalid."""


class StudentSyncLocalDatabaseError(StudentMetadataSyncError):
    """Raised when reading or writing local student metadata fails."""


def _extract_error_detail(response: Any) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    except Exception:
        pass
    return f"HTTP {getattr(response, 'status_code', 'unknown')}"


def _infer_denied_status(detail: str) -> str:
    if "revoked" in detail.lower():
        return "REVOKED"
    return "SUSPENDED"


class StudentMetadataSyncService:
    """Downloads full snapshots and incremental student metadata into encrypted SQLite."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        auth_service: DeviceAuthService,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        page_limit: int = DEFAULT_PAGE_LIMIT,
        timeout: float = 15.0,
        sync_gate: Optional[SyncTransitionGate] = None,
    ) -> None:
        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or not (1 <= page_limit <= MAX_PAGE_LIMIT):
            raise ValueError(f"page_limit must be an integer between 1 and {MAX_PAGE_LIMIT}")
        self._local_db = local_db
        self._auth_service = auth_service
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._page_limit = page_limit
        self._timeout = timeout
        self._sync_lock = threading.Lock()
        self._sync_gate: SyncTransitionGate = sync_gate or local_db.sync_gate

    def _load_device_config(self) -> dict[str, Any]:
        try:
            config = self._local_db.load_device_config()
        except sqlite3.Error as exc:
            raise StudentSyncLocalDatabaseError(f"Failed to read device_config: {exc}") from exc
        if config is None:
            raise StudentSyncAuthenticationError("Local device configuration is missing")
        return config

    def _get_token_mapped(self) -> str:
        try:
            return self._auth_service.get_valid_token()
        except DeviceNetworkError as exc:
            raise StudentSyncNetworkError(str(exc)) from exc
        except (DeviceInvalidCredentialsError, DeviceAccessDeniedError, DeviceAuthError) as exc:
            raise StudentSyncAuthenticationError(str(exc)) from exc

    def _authenticated_get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        token = self._get_token_mapped()

        for attempt in range(2):
            headers = {"Authorization": f"Bearer {token}"}
            try:
                response = self._transport.request(
                    "GET",
                    url,
                    params=params,
                    headers=headers,
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                raise StudentSyncNetworkError(f"Network error during GET {path}: {exc}") from exc

            status_code = getattr(response, "status_code", None)
            if status_code == 401:
                self._auth_service.clear_token()
                if attempt == 0:
                    token = self._get_token_mapped()
                    continue
                raise StudentSyncAuthenticationError(_extract_error_detail(response))

            if status_code == 403:
                detail = _extract_error_detail(response)
                self._auth_service.clear_token()
                try:
                    self._local_db.update_device_status(_infer_denied_status(detail))
                except sqlite3.Error:
                    pass
                raise StudentSyncAuthenticationError(detail)

            if status_code != 200:
                raise StudentSyncInvalidResponseError(
                    f"Unexpected status {status_code} from GET {path}: {_extract_error_detail(response)}"
                )

            try:
                data = response.json()
            except Exception as exc:
                raise StudentSyncInvalidResponseError(f"Invalid JSON from GET {path}") from exc

            if not isinstance(data, dict):
                raise StudentSyncInvalidResponseError(f"Expected JSON object from GET {path}")
            return data

        raise StudentSyncAuthenticationError("Device authentication failed after retry")

    def _validate_institute(self, data: dict[str, Any], expected_institute_id: int) -> None:
        inst_id = data.get("institute_id")
        if inst_id != expected_institute_id:
            raise StudentSyncInstituteMismatchError(
                f"Response institute_id {inst_id!r} does not match {expected_institute_id!r}"
            )

    def _reset_interrupted_snapshot_state(self) -> int:
        try:
            sync_state = self._local_db.get_student_sync_state()
            existing_last_cursor = int(sync_state["last_cursor"]) if sync_state is not None else 0
            self._local_db.clear_student_metadata_staging()
            if sync_state is not None and sync_state.get("snapshot_in_progress"):
                self._local_db.update_student_sync_state(
                    existing_last_cursor,
                    snapshot_in_progress=False,
                    snapshot_cursor=None,
                    after_student_id=0,
                )
            return existing_last_cursor
        except sqlite3.Error as exc:
            raise StudentSyncLocalDatabaseError(f"Failed to reset metadata staging state: {exc}") from exc

    @staticmethod
    def _validate_active_item(item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise StudentSyncInvalidResponseError("Student metadata item must be an object")
        student_id = item.get("student_id")
        if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
            raise StudentSyncInvalidResponseError("Invalid student_id in metadata item")
        if item.get("student_status") != "ACTIVE":
            raise StudentSyncInvalidResponseError(
                f"Non-ACTIVE student status {item.get('student_status')!r} in active metadata payload"
            )
        for field in ("student_name", "roll_number", "class_name", "section_name"):
            val = item.get(field)
            if not isinstance(val, str) or not val.strip():
                raise StudentSyncInvalidResponseError(f"Invalid or missing {field} in metadata item")
        return {
            "student_id": student_id,
            "student_name": item["student_name"].strip(),
            "roll_number": item["roll_number"].strip(),
            "class_name": item["class_name"].strip(),
            "section_name": item["section_name"].strip(),
            "student_status": "ACTIVE",
        }

    def sync_full_snapshot(self) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise StudentSyncInProgressError("Student metadata synchronization is already in progress")
            try:
                return self._sync_full_snapshot_locked()
            finally:
                self._sync_lock.release()

    def _sync_full_snapshot_locked(self) -> dict[str, Any]:
        config = self._load_device_config()
        expected_institute_id = config["institute_id"]
        existing_last_cursor = self._reset_interrupted_snapshot_state()

        snapshot_cursor: Optional[int] = None
        after_student_id = 0
        total_staged = 0
        pages_fetched = 0

        for _ in range(MAX_SNAPSHOT_PAGES):
            params: dict[str, Any] = {
                "after_student_id": after_student_id,
                "limit": self._page_limit,
            }
            if snapshot_cursor is not None:
                params["snapshot_cursor"] = snapshot_cursor

            data = self._authenticated_get("/device/students/snapshot", params)
            self._validate_institute(data, expected_institute_id)

            page_cursor = data.get("snapshot_cursor")
            if isinstance(page_cursor, bool) or not isinstance(page_cursor, int) or page_cursor < 0:
                raise StudentSnapshotPaginationError("Invalid snapshot_cursor in response")

            if snapshot_cursor is None:
                snapshot_cursor = page_cursor
                try:
                    self._local_db.update_student_sync_state(
                        existing_last_cursor,
                        snapshot_in_progress=True,
                        snapshot_cursor=snapshot_cursor,
                        after_student_id=after_student_id,
                    )
                except sqlite3.Error as exc:
                    raise StudentSyncLocalDatabaseError(f"Failed to persist metadata snapshot state: {exc}") from exc
            elif page_cursor != snapshot_cursor:
                raise StudentSnapshotPaginationError(
                    f"snapshot_cursor changed mid-snapshot: expected {snapshot_cursor}, got {page_cursor}"
                )

            items = data.get("items")
            if not isinstance(items, list):
                raise StudentSyncInvalidResponseError("Snapshot 'items' must be a list")

            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise StudentSyncInvalidResponseError("Snapshot 'has_more' must be a boolean")

            next_after = data.get("next_after_student_id")
            if has_more:
                if not items:
                    raise StudentSnapshotPaginationError("Snapshot has_more=True with empty items")
                if (
                    isinstance(next_after, bool)
                    or not isinstance(next_after, int)
                    or next_after <= after_student_id
                ):
                    raise StudentSnapshotPaginationError(
                        f"Snapshot pagination made no forward progress: after={after_student_id}, next={next_after!r}"
                    )

            for raw_item in items:
                clean = self._validate_active_item(raw_item)
                try:
                    self._local_db.upsert_student_metadata_staging(**clean)
                except sqlite3.Error as exc:
                    raise StudentSyncLocalDatabaseError(f"Failed to stage student metadata: {exc}") from exc
                total_staged += 1

            pages_fetched += 1
            if not has_more:
                break

            after_student_id = next_after
            try:
                self._local_db.update_student_sync_state(
                    existing_last_cursor,
                    snapshot_in_progress=True,
                    snapshot_cursor=snapshot_cursor,
                    after_student_id=after_student_id,
                )
            except sqlite3.Error as exc:
                raise StudentSyncLocalDatabaseError(f"Failed to update metadata snapshot progress: {exc}") from exc
        else:
            raise StudentSnapshotPaginationError("Exceeded maximum student snapshot pagination limit")

        assert snapshot_cursor is not None
        try:
            self._local_db.commit_student_snapshot_atomically(snapshot_cursor)
        except sqlite3.Error as exc:
            raise StudentSyncLocalDatabaseError(f"Failed to commit student metadata snapshot: {exc}") from exc

        inc_result = self._sync_incremental_locked(_allow_resync=False)
        logger.info(
            "Completed full student metadata snapshot: staged=%d pages=%d final_cursor=%s",
            total_staged,
            pages_fetched,
            inc_result["last_cursor"],
        )
        return {
            "mode": "full_snapshot",
            "snapshot_cursor": snapshot_cursor,
            "staged_count": total_staged,
            "pages_fetched": pages_fetched,
            "incremental_changes_applied": inc_result["changes_applied"],
            "last_cursor": inc_result["last_cursor"],
        }

    def sync_incremental(self) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise StudentSyncInProgressError("Student metadata synchronization is already in progress")
            try:
                return self._sync_incremental_locked()
            finally:
                self._sync_lock.release()

    def _sync_incremental_locked(self, *, _allow_resync: bool = True) -> dict[str, Any]:
        config = self._load_device_config()
        expected_institute_id = config["institute_id"]

        try:
            sync_state = self._local_db.get_student_sync_state()
        except sqlite3.Error as exc:
            raise StudentSyncLocalDatabaseError(f"Failed to read student_sync_state: {exc}") from exc

        cursor = int(sync_state["last_cursor"]) if sync_state is not None else 0
        total_changes = 0
        pages_fetched = 0

        for _ in range(MAX_INCREMENTAL_PAGES):
            params = {"cursor": cursor, "limit": self._page_limit}
            data = self._authenticated_get("/device/students/changes", params)
            self._validate_institute(data, expected_institute_id)

            resync_required = data.get("resync_required")
            if not isinstance(resync_required, bool):
                raise StudentSyncInvalidResponseError("Changes 'resync_required' must be a boolean")
            if resync_required:
                if not _allow_resync:
                    raise StudentSyncInvalidResponseError(
                        "Server reported resync_required immediately after completing student snapshot"
                    )
                logger.info("Backend requested full student metadata resync")
                return self._sync_full_snapshot_locked()

            next_cursor = data.get("next_cursor")
            if isinstance(next_cursor, bool) or not isinstance(next_cursor, int) or next_cursor < cursor:
                raise StudentSyncInvalidResponseError(
                    f"Invalid next_cursor {next_cursor!r} for current cursor {cursor}"
                )

            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise StudentSyncInvalidResponseError("Changes 'has_more' must be a boolean")

            changes = data.get("changes")
            if not isinstance(changes, list):
                raise StudentSyncInvalidResponseError("Changes 'changes' must be a list")

            if has_more and not changes:
                raise StudentSyncInvalidResponseError("Changes has_more=True with empty changes list")
            if has_more and next_cursor <= cursor:
                raise StudentSyncInvalidResponseError(
                    f"Incremental pagination made no forward progress: cursor={cursor}, next_cursor={next_cursor}"
                )

            validated_changes: list[dict[str, Any]] = []
            for chg in changes:
                if not isinstance(chg, dict):
                    raise StudentSyncInvalidResponseError("Change entry must be a JSON object")
                chg_type = chg.get("change_type")
                if chg_type == "UPSERT":
                    clean = self._validate_active_item(chg)
                    validated_changes.append({"change_id": chg.get("change_id"), "change_type": "UPSERT", **clean})
                elif chg_type == "DELETE":
                    sid = chg.get("student_id")
                    if isinstance(sid, bool) or not isinstance(sid, int) or sid <= 0:
                        raise StudentSyncInvalidResponseError("Invalid student_id in DELETE change")
                    validated_changes.append({"change_id": chg.get("change_id"), "change_type": "DELETE", "student_id": sid})
                else:
                    raise StudentSyncInvalidResponseError(f"Unsupported change_type: {chg_type!r}")

            try:
                self._local_db.apply_student_changes_atomically(validated_changes, next_cursor)
            except ValueError as exc:
                raise StudentSyncInvalidResponseError(str(exc)) from exc
            except sqlite3.Error as exc:
                raise StudentSyncLocalDatabaseError(f"Failed to apply student changes: {exc}") from exc

            cursor = next_cursor
            total_changes += len(validated_changes)
            pages_fetched += 1

            if not has_more:
                break
        else:
            raise StudentSyncInvalidResponseError("Exceeded maximum student incremental pagination limit")

        logger.info(
            "Completed incremental student metadata sync: changes=%d pages=%d cursor=%s",
            total_changes,
            pages_fetched,
            cursor,
        )
        return {
            "mode": "incremental",
            "changes_applied": total_changes,
            "pages_fetched": pages_fetched,
            "last_cursor": cursor,
        }

    def sync(self) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise StudentSyncInProgressError("Student metadata synchronization is already in progress")
            try:
                self._load_device_config()
                try:
                    sync_state = self._local_db.get_student_sync_state()
                except sqlite3.Error as exc:
                    raise StudentSyncLocalDatabaseError(f"Failed to read student_sync_state: {exc}") from exc

                if sync_state is None or bool(sync_state.get("snapshot_in_progress")):
                    return self._sync_full_snapshot_locked()
                return self._sync_incremental_locked()
            finally:
                self._sync_lock.release()

    def get_sync_status(self) -> dict[str, Any]:
        try:
            sync_state = self._local_db.get_student_sync_state()
        except sqlite3.Error as exc:
            raise StudentSyncLocalDatabaseError(f"Failed to read student sync status: {exc}") from exc
        return {
            "last_cursor": int(sync_state["last_cursor"]) if sync_state is not None else 0,
            "snapshot_in_progress": bool(sync_state["snapshot_in_progress"]) if sync_state is not None else False,
            "sync_running": self._sync_lock.locked(),
        }
