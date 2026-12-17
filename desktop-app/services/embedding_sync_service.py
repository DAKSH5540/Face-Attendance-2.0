import json
import logging
import math
import sqlite3
import threading
from datetime import datetime, timezone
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

DEFAULT_MODEL_VERSION = "dlib-128d"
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


class EmbeddingSyncError(Exception):
    """Base exception for desktop embedding synchronization errors."""


class SyncInProgressError(EmbeddingSyncError):
    """Raised when a synchronization run is already active in this process."""


class SyncNetworkError(EmbeddingSyncError):
    """Raised on network or transport failure during synchronization."""


class SyncAuthenticationError(EmbeddingSyncError):
    """Raised when device authentication fails or access is denied (401/403)."""


class SyncInvalidResponseError(EmbeddingSyncError):
    """Raised when the backend returns an unexpected or malformed response."""


class SyncModelVersionMismatchError(EmbeddingSyncError):
    """Raised when the backend response or item has an unexpected model_version."""


class SyncInstituteMismatchError(EmbeddingSyncError):
    """Raised when the backend response institute_id does not match local device_config."""


class SnapshotPaginationError(EmbeddingSyncError):
    """Raised when snapshot pagination cursor or progress is invalid."""


class SyncLocalDatabaseError(EmbeddingSyncError):
    """Raised when reading from or writing to LocalDatabase fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    return "SUSPENDED"


def _validate_embedding_payload(embedding_str: Any) -> str:
    if not isinstance(embedding_str, str) or not embedding_str.strip():
        raise SyncInvalidResponseError("Embedding payload must be a non-empty JSON string")
    try:
        parsed = json.loads(embedding_str)
    except Exception as exc:
        raise SyncInvalidResponseError("Embedding payload is not valid JSON") from exc

    if not isinstance(parsed, list) or len(parsed) == 0:
        raise SyncInvalidResponseError("Embedding payload must be a non-empty JSON array")
    for val in parsed:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise SyncInvalidResponseError("Embedding vector must contain only finite numbers")
    return embedding_str


class EmbeddingSyncService:
    """Downloads full snapshots and incremental embedding changes into encrypted SQLite."""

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
            raise SyncLocalDatabaseError(f"Failed to read device_config: {exc}") from exc
        if config is None:
            raise SyncAuthenticationError("Local device configuration is missing")
        return config

    def _get_token_mapped(self) -> str:
        try:
            return self._auth_service.get_valid_token()
        except DeviceNetworkError as exc:
            raise SyncNetworkError(str(exc)) from exc
        except (DeviceInvalidCredentialsError, DeviceAccessDeniedError, DeviceAuthError) as exc:
            raise SyncAuthenticationError(str(exc)) from exc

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
                raise SyncNetworkError(f"Network error during GET {path}: {exc}") from exc

            status_code = getattr(response, "status_code", None)
            if status_code == 401:
                self._auth_service.clear_token()
                if attempt == 0:
                    token = self._get_token_mapped()
                    continue
                raise SyncAuthenticationError(_extract_error_detail(response))

            if status_code == 403:
                detail = _extract_error_detail(response)
                self._auth_service.clear_token()
                try:
                    self._local_db.update_device_status(_infer_denied_status(detail))
                except sqlite3.Error:
                    pass
                raise SyncAuthenticationError(detail)

            if status_code != 200:
                raise SyncInvalidResponseError(
                    f"Unexpected status {status_code} from GET {path}: {_extract_error_detail(response)}"
                )

            try:
                data = response.json()
            except Exception as exc:
                raise SyncInvalidResponseError(f"Invalid JSON from GET {path}") from exc

            if not isinstance(data, dict):
                raise SyncInvalidResponseError(f"Expected JSON object from GET {path}")
            return data

        raise SyncAuthenticationError("Device authentication failed after retry")

    def _validate_response_identity(
        self,
        data: dict[str, Any],
        *,
        expected_institute_id: int,
        expected_model_version: str,
    ) -> None:
        inst_id = data.get("institute_id")
        if inst_id != expected_institute_id:
            raise SyncInstituteMismatchError(
                f"Response institute_id {inst_id!r} does not match {expected_institute_id!r}"
            )
        resp_model = data.get("model_version")
        if resp_model != expected_model_version:
            raise SyncModelVersionMismatchError(
                f"Response model_version {resp_model!r} does not match {expected_model_version!r}"
            )

    def _reset_interrupted_snapshot_state(self, model_version: str) -> int:
        """Clear incomplete staging and snapshot_in_progress without touching active_embeddings or last_cursor."""
        try:
            sync_state = self._local_db.get_sync_state(model_version)
            existing_last_cursor = int(sync_state["last_cursor"]) if sync_state is not None else 0
            self._local_db.clear_staging()
            if sync_state is not None and sync_state.get("snapshot_in_progress"):
                self._local_db.save_sync_cursor(
                    model_version,
                    existing_last_cursor,
                    snapshot_in_progress=False,
                    snapshot_cursor=None,
                    after_student_id=0,
                )
            return existing_last_cursor
        except sqlite3.Error as exc:
            raise SyncLocalDatabaseError(f"Failed to reset staging state: {exc}") from exc

    def sync_full_snapshot(self, model_version: Optional[str] = None) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise SyncInProgressError("Synchronization is already in progress")
            try:
                return self._sync_full_snapshot_locked(model_version=model_version)
            finally:
                self._sync_lock.release()

    def _sync_full_snapshot_locked(self, model_version: Optional[str] = None) -> dict[str, Any]:
        config = self._load_device_config()
        target_model = model_version or config.get("model_version") or DEFAULT_MODEL_VERSION
        expected_institute_id = config["institute_id"]

        existing_last_cursor = self._reset_interrupted_snapshot_state(target_model)

        snapshot_cursor: Optional[int] = None
        after_student_id = 0
        total_staged = 0
        pages_fetched = 0

        for _ in range(MAX_SNAPSHOT_PAGES):
            params: dict[str, Any] = {
                "model_version": target_model,
                "after_student_id": after_student_id,
                "limit": self._page_limit,
            }
            if snapshot_cursor is not None:
                params["snapshot_cursor"] = snapshot_cursor

            data = self._authenticated_get("/device/embeddings/snapshot", params)
            self._validate_response_identity(
                data,
                expected_institute_id=expected_institute_id,
                expected_model_version=target_model,
            )

            page_cursor = data.get("snapshot_cursor")
            if isinstance(page_cursor, bool) or not isinstance(page_cursor, int) or page_cursor < 0:
                raise SnapshotPaginationError("Invalid snapshot_cursor in response")

            if snapshot_cursor is None:
                snapshot_cursor = page_cursor
                try:
                    self._local_db.save_sync_cursor(
                        target_model,
                        existing_last_cursor,
                        snapshot_in_progress=True,
                        snapshot_cursor=snapshot_cursor,
                        after_student_id=after_student_id,
                    )
                except sqlite3.Error as exc:
                    raise SyncLocalDatabaseError(f"Failed to persist snapshot state: {exc}") from exc
            elif page_cursor != snapshot_cursor:
                raise SnapshotPaginationError(
                    f"snapshot_cursor changed mid-snapshot: expected {snapshot_cursor}, got {page_cursor}"
                )

            items = data.get("items")
            if not isinstance(items, list):
                raise SyncInvalidResponseError("Snapshot 'items' must be a list")

            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise SyncInvalidResponseError("Snapshot 'has_more' must be a boolean")

            next_after = data.get("next_after_student_id")
            if has_more:
                if not items:
                    raise SnapshotPaginationError("Snapshot has_more=True with empty items")
                if (
                    isinstance(next_after, bool)
                    or not isinstance(next_after, int)
                    or next_after <= after_student_id
                ):
                    raise SnapshotPaginationError(
                        f"Snapshot pagination made no forward progress: after_student_id={after_student_id}, next={next_after!r}"
                    )

            for item in items:
                if not isinstance(item, dict):
                    raise SyncInvalidResponseError("Snapshot item must be an object")
                student_id = item.get("student_id")
                embedding_id = item.get("embedding_id")
                item_model = item.get("model_version")
                if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
                    raise SyncInvalidResponseError("Invalid student_id in snapshot item")
                if isinstance(embedding_id, bool) or not isinstance(embedding_id, int) or embedding_id <= 0:
                    raise SyncInvalidResponseError("Invalid embedding_id in snapshot item")
                if item_model != target_model:
                    raise SyncModelVersionMismatchError(
                        f"Snapshot item model_version {item_model!r} does not match {target_model!r}"
                    )
                embedding_str = _validate_embedding_payload(item.get("embedding"))
                updated_at = item.get("updated_at")
                if updated_at is not None and not isinstance(updated_at, str):
                    updated_at = str(updated_at)

                try:
                    self._local_db.upsert_staging_embedding(
                        student_id=student_id,
                        embedding_id=embedding_id,
                        model_version=target_model,
                        embedding_str=embedding_str,
                        updated_at=updated_at,
                    )
                except sqlite3.Error as exc:
                    raise SyncLocalDatabaseError(f"Failed to stage embedding: {exc}") from exc
                total_staged += 1

            pages_fetched += 1
            if not has_more:
                break

            after_student_id = next_after
            try:
                self._local_db.save_sync_cursor(
                    target_model,
                    existing_last_cursor,
                    snapshot_in_progress=True,
                    snapshot_cursor=snapshot_cursor,
                    after_student_id=after_student_id,
                )
            except sqlite3.Error as exc:
                raise SyncLocalDatabaseError(f"Failed to update snapshot progress: {exc}") from exc
        else:
            raise SnapshotPaginationError("Exceeded maximum snapshot pagination limit")

        assert snapshot_cursor is not None
        try:
            self._local_db.commit_snapshot_atomically(target_model, snapshot_cursor)
        except sqlite3.Error as exc:
            raise SyncLocalDatabaseError(f"Failed to commit snapshot: {exc}") from exc

        # Immediately apply any incremental changes committed after snapshot_cursor.
        inc_result = self._sync_incremental_locked(
            model_version=target_model,
            _allow_resync=False,
        )

        logger.info(
            "Completed full snapshot sync: model=%s staged=%d pages=%d final_cursor=%s",
            target_model,
            total_staged,
            pages_fetched,
            inc_result["last_cursor"],
        )
        return {
            "mode": "full_snapshot",
            "model_version": target_model,
            "snapshot_cursor": snapshot_cursor,
            "staged_count": total_staged,
            "pages_fetched": pages_fetched,
            "incremental_changes_applied": inc_result["changes_applied"],
            "last_cursor": inc_result["last_cursor"],
        }

    def sync_incremental(self, model_version: Optional[str] = None) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise SyncInProgressError("Synchronization is already in progress")
            try:
                return self._sync_incremental_locked(model_version=model_version)
            finally:
                self._sync_lock.release()

    def _sync_incremental_locked(
        self,
        model_version: Optional[str] = None,
        *,
        _allow_resync: bool = True,
    ) -> dict[str, Any]:
        config = self._load_device_config()
        target_model = model_version or config.get("model_version") or DEFAULT_MODEL_VERSION
        expected_institute_id = config["institute_id"]

        try:
            sync_state = self._local_db.get_sync_state(target_model)
        except sqlite3.Error as exc:
            raise SyncLocalDatabaseError(f"Failed to read sync_state: {exc}") from exc

        cursor = int(sync_state["last_cursor"]) if sync_state is not None else 0
        total_changes = 0
        pages_fetched = 0

        for _ in range(MAX_INCREMENTAL_PAGES):
            params = {
                "cursor": cursor,
                "model_version": target_model,
                "limit": self._page_limit,
            }
            data = self._authenticated_get("/device/embeddings/changes", params)
            self._validate_response_identity(
                data,
                expected_institute_id=expected_institute_id,
                expected_model_version=target_model,
            )

            resync_required = data.get("resync_required")
            if not isinstance(resync_required, bool):
                raise SyncInvalidResponseError("Changes 'resync_required' must be a boolean")
            if resync_required:
                if not _allow_resync:
                    raise SyncInvalidResponseError(
                        "Server reported resync_required immediately after completing full snapshot"
                    )
                logger.info("Backend requested full resync for model=%s", target_model)
                return self._sync_full_snapshot_locked(model_version=target_model)

            next_cursor = data.get("next_cursor")
            if isinstance(next_cursor, bool) or not isinstance(next_cursor, int) or next_cursor < cursor:
                raise SyncInvalidResponseError(
                    f"Invalid next_cursor {next_cursor!r} for current cursor {cursor}"
                )

            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise SyncInvalidResponseError("Changes 'has_more' must be a boolean")

            changes = data.get("changes")
            if not isinstance(changes, list):
                raise SyncInvalidResponseError("Changes 'changes' must be a list")

            if has_more and not changes:
                raise SyncInvalidResponseError("Changes has_more=True with empty changes list")
            if has_more and next_cursor <= cursor:
                raise SyncInvalidResponseError(
                    f"Incremental pagination made no forward progress: cursor={cursor}, next_cursor={next_cursor}"
                )

            validated_changes: list[dict[str, Any]] = []
            for chg in changes:
                if not isinstance(chg, dict):
                    raise SyncInvalidResponseError("Change entry must be a JSON object")
                chg_model = chg.get("model_version")
                if chg_model != target_model:
                    raise SyncModelVersionMismatchError(
                        f"Change item model_version {chg_model!r} does not match {target_model!r}"
                    )
                if chg.get("change_type") == "UPSERT":
                    _validate_embedding_payload(chg.get("embedding"))
                validated_changes.append(chg)

            try:
                self._local_db.apply_embedding_changes_atomically(
                    target_model, validated_changes, next_cursor
                )
            except ValueError as exc:
                raise SyncInvalidResponseError(str(exc)) from exc
            except sqlite3.Error as exc:
                raise SyncLocalDatabaseError(f"Failed to apply incremental changes: {exc}") from exc

            cursor = next_cursor
            total_changes += len(validated_changes)
            pages_fetched += 1

            if not has_more:
                break
        else:
            raise SyncInvalidResponseError("Exceeded maximum incremental pagination limit")

        try:
            self._local_db.update_device_status(
                config["device_status"],
                last_sync_at=_utc_now_iso(),
            )
        except sqlite3.Error as exc:
            raise SyncLocalDatabaseError(f"Failed to update last_sync_at: {exc}") from exc

        logger.info(
            "Completed incremental sync: model=%s changes=%d pages=%d cursor=%s",
            target_model,
            total_changes,
            pages_fetched,
            cursor,
        )
        return {
            "mode": "incremental",
            "model_version": target_model,
            "changes_applied": total_changes,
            "pages_fetched": pages_fetched,
            "last_cursor": cursor,
        }

    def sync(self, model_version: Optional[str] = None) -> dict[str, Any]:
        with self._sync_gate.sync_session():
            if not self._sync_lock.acquire(blocking=False):
                raise SyncInProgressError("Synchronization is already in progress")
            try:
                config = self._load_device_config()
                target_model = model_version or config.get("model_version") or DEFAULT_MODEL_VERSION
                try:
                    sync_state = self._local_db.get_sync_state(target_model)
                except sqlite3.Error as exc:
                    raise SyncLocalDatabaseError(f"Failed to read sync_state: {exc}") from exc

                if sync_state is None or bool(sync_state.get("snapshot_in_progress")):
                    return self._sync_full_snapshot_locked(model_version=target_model)
                return self._sync_incremental_locked(model_version=target_model)
            finally:
                self._sync_lock.release()

    def get_sync_status(self, model_version: Optional[str] = None) -> dict[str, Any]:
        try:
            config = self._local_db.load_device_config()
            target_model = (
                model_version
                or (config.get("model_version") if config else None)
                or DEFAULT_MODEL_VERSION
            )
            sync_state = self._local_db.get_sync_state(target_model)
        except sqlite3.Error as exc:
            raise SyncLocalDatabaseError(f"Failed to read sync status: {exc}") from exc

        return {
            "model_version": target_model,
            "last_cursor": int(sync_state["last_cursor"]) if sync_state is not None else 0,
            "last_sync_at": config.get("last_sync_at") if config is not None else None,
            "snapshot_in_progress": (
                bool(sync_state["snapshot_in_progress"]) if sync_state is not None else False
            ),
            "sync_running": self._sync_lock.locked(),
        }
