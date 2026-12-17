import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Protocol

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

MAX_BATCH_SIZE = 100
DEFAULT_BATCH_SIZE = 100
MAX_BACKOFF_SECONDS = 900
BASE_BACKOFF_SECONDS = 5

SYNCED_OUTCOMES = frozenset(
    {"CREATED", "DUPLICATE_EVENT", "ALREADY_SYNCED", "ALREADY_MARKED_TODAY"}
)
TERMINAL_REJECTED_OUTCOMES = frozenset(
    {"INVALID_STUDENT", "INVALID_TIMESTAMP", "EVENT_ID_PAYLOAD_MISMATCH"}
)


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


class AttendanceSyncError(Exception):
    """Base exception for desktop offline attendance synchronization errors."""


class AttendanceSyncInProgressError(AttendanceSyncError):
    """Raised when an attendance upload is already running in this process."""


class AttendanceNetworkError(AttendanceSyncError):
    """Raised on network or timeout failure during attendance upload."""


class AttendanceAuthenticationError(AttendanceSyncError):
    """Raised on 401/403 authentication or authorization failures."""


class AttendanceRetryableServerError(AttendanceSyncError):
    """Raised on HTTP 429 or 5xx responses after scheduling retry backoff."""


class AttendanceBadRequestError(AttendanceSyncError):
    """Raised on HTTP 400 or 422 responses without retrying indefinitely."""


class AttendanceInvalidResponseError(AttendanceSyncError):
    """Raised when the backend batch response is malformed or inconsistent."""


class AttendanceLocalDatabaseError(AttendanceSyncError):
    """Raised when reading or updating the local attendance queue fails."""


def _default_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def compute_retry_delay_seconds(retry_count: int) -> int:
    count = max(0, int(retry_count))
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2**count))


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


def _parse_server_ack_timestamp(raw_value: Any) -> Optional[str]:
    """Parse backend server_ack_at_utc into UTC ISO-8601, or return None if absent/invalid.

    Never substitutes device local time when the server timestamp is missing or malformed.
    """
    if raw_value is None:
        return None
    if not isinstance(raw_value, str) or not raw_value.strip():
        logger.warning("Ignoring non-string/empty server_ack_at_utc in batch response")
        return None
    try:
        parsed = datetime.fromisoformat(raw_value.strip().replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Ignoring malformed server_ack_at_utc=%r in batch response", raw_value)
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning("Ignoring naive server_ack_at_utc=%r in batch response", raw_value)
        return None
    return parsed.astimezone(timezone.utc).isoformat()


class AttendanceSyncService:
    """Uploads queued offline attendance events to /api/v1/device/attendance/batch."""

    def __init__(
        self,
        *,
        local_db: LocalDatabase,
        auth_service: DeviceAuthService,
        base_url: str = BASE_URL,
        transport: Optional[HttpTransport] = None,
        clock_utc: Callable[[], datetime] = _default_utc_now,
        timeout: float = 15.0,
        sync_gate: Optional[SyncTransitionGate] = None,
    ) -> None:
        self._local_db = local_db
        self._auth_service = auth_service
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._clock_utc = clock_utc
        self._timeout = timeout
        self._upload_lock = threading.Lock()
        self._sync_gate: SyncTransitionGate = sync_gate or local_db.sync_gate

    def _get_queue_counts(self, now_iso: str) -> dict[str, int]:
        conn = self._local_db._connect()
        try:
            rows = conn.execute(
                """
                SELECT sync_status, COUNT(*) AS cnt
                FROM attendance_queue
                GROUP BY sync_status
                """
            ).fetchall()
            counts = {"PENDING": 0, "SYNCED": 0, "TERMINAL_REJECTED": 0}
            for row in rows:
                counts[row["sync_status"]] = int(row["cnt"])
            eligible = conn.execute(
                """
                SELECT COUNT(*) FROM attendance_queue
                WHERE sync_status = 'PENDING'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                """,
                (now_iso,),
            ).fetchone()[0]
            counts["eligible_pending"] = int(eligible)
            return counts
        finally:
            conn.close()

    def get_attendance_sync_status(self) -> dict[str, Any]:
        now_iso = self._clock_utc().astimezone(timezone.utc).isoformat()
        try:
            counts = self._get_queue_counts(now_iso)
        except sqlite3.Error as exc:
            raise AttendanceLocalDatabaseError(
                f"Failed to query attendance queue status: {exc}"
            ) from exc

        return {
            "pending": counts["PENDING"],
            "eligible_pending": counts["eligible_pending"],
            "synced": counts["SYNCED"],
            "terminal_rejected": counts["TERMINAL_REJECTED"],
            "upload_running": self._upload_lock.locked(),
        }

    def _get_token_mapped(self) -> str:
        try:
            return self._auth_service.get_valid_token()
        except DeviceNetworkError as exc:
            raise AttendanceNetworkError(str(exc)) from exc
        except (DeviceInvalidCredentialsError, DeviceAccessDeniedError, DeviceAuthError) as exc:
            raise AttendanceAuthenticationError(str(exc)) from exc

    def _schedule_batch_retries(
        self,
        pending_rows: list[dict[str, Any]],
        *,
        now_utc: datetime,
        reason: str,
    ) -> int:
        scheduled = 0
        for row in pending_rows:
            delay = compute_retry_delay_seconds(int(row.get("retry_count") or 0))
            next_retry_iso = (now_utc + timedelta(seconds=delay)).isoformat()
            self._local_db.schedule_attendance_retry(
                row["client_event_id"],
                next_retry_iso,
                server_outcome=reason,
            )
            scheduled += 1
        return scheduled

    def sync_pending_attendance(self, batch_size: int = DEFAULT_BATCH_SIZE) -> dict[str, int]:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not (1 <= batch_size <= MAX_BATCH_SIZE):
            raise ValueError(f"batch_size must be an integer between 1 and {MAX_BATCH_SIZE}")

        with self._sync_gate.sync_session():
            if not self._upload_lock.acquire(blocking=False):
                raise AttendanceSyncInProgressError("Attendance upload is already in progress")

            try:
                return self._sync_pending_attendance_locked(batch_size=batch_size)
            finally:
                self._upload_lock.release()

    def _sync_pending_attendance_locked(self, *, batch_size: int) -> dict[str, int]:
        try:
            now_utc = self._clock_utc().astimezone(timezone.utc)
            now_iso = now_utc.isoformat()

            try:
                config = self._local_db.load_device_config()
            except sqlite3.Error as exc:
                raise AttendanceLocalDatabaseError(f"Failed to load device_config: {exc}") from exc
            if config is None:
                raise AttendanceAuthenticationError("Local device configuration is missing")

            try:
                pending_rows = self._local_db.get_pending_attendance(
                    limit=batch_size,
                    now_utc=now_iso,
                )
            except sqlite3.Error as exc:
                raise AttendanceLocalDatabaseError(f"Failed to read pending attendance: {exc}") from exc

            if not pending_rows:
                counts = self._get_queue_counts(now_iso)
                return {
                    "received": 0,
                    "synced": 0,
                    "terminal_rejected": 0,
                    "retry_scheduled": 0,
                    "still_pending": counts["PENDING"],
                }

            events_payload: list[dict[str, Any]] = []
            for row in pending_rows:
                evt: dict[str, Any] = {
                    "client_event_id": row["client_event_id"],
                    "student_id": row["student_id"],
                    "device_event_time": row["device_event_time_utc"],
                }
                if row["confidence_score"] is not None:
                    evt["confidence_score"] = row["confidence_score"]
                events_payload.append(evt)

            url = f"{self._base_url}/device/attendance/batch"
            try:
                token = self._get_token_mapped()
            except AttendanceNetworkError:
                self._schedule_batch_retries(
                    pending_rows, now_utc=now_utc, reason="NETWORK_ERROR"
                )
                raise

            response = None
            for attempt in range(2):
                headers = {"Authorization": f"Bearer {token}"}
                try:
                    response = self._transport.request(
                        "POST",
                        url,
                        json={"events": events_payload},
                        headers=headers,
                        timeout=self._timeout,
                    )
                except requests.RequestException as exc:
                    self._schedule_batch_retries(
                        pending_rows, now_utc=now_utc, reason="NETWORK_ERROR"
                    )
                    raise AttendanceNetworkError(
                        f"Network error during attendance batch upload: {exc}"
                    ) from exc

                status_code = getattr(response, "status_code", None)
                if status_code == 401:
                    self._auth_service.clear_token()
                    if attempt == 0:
                        token = self._get_token_mapped()
                        continue
                    raise AttendanceAuthenticationError(_extract_error_detail(response))

                if status_code == 403:
                    detail = _extract_error_detail(response)
                    self._auth_service.clear_token()
                    try:
                        self._local_db.update_device_status(_infer_denied_status(detail))
                    except sqlite3.Error:
                        pass
                    raise AttendanceAuthenticationError(detail)

                if status_code == 429 or (isinstance(status_code, int) and 500 <= status_code < 600):
                    self._schedule_batch_retries(
                        pending_rows, now_utc=now_utc, reason=f"HTTP_{status_code}"
                    )
                    raise AttendanceRetryableServerError(
                        f"Retryable server error HTTP {status_code}: {_extract_error_detail(response)}"
                    )

                if status_code in (400, 422):
                    raise AttendanceBadRequestError(
                        f"Batch rejected with HTTP {status_code}: {_extract_error_detail(response)}"
                    )

                if status_code != 200:
                    raise AttendanceInvalidResponseError(
                        f"Unexpected HTTP {status_code} from attendance batch endpoint"
                    )
                break

            assert response is not None
            try:
                data = response.json()
            except Exception as exc:
                raise AttendanceInvalidResponseError("Attendance batch response is not valid JSON") from exc

            if not isinstance(data, dict):
                raise AttendanceInvalidResponseError("Attendance batch response must be a JSON object")

            if data.get("device_id") != config["device_id"] or data.get("institute_id") != config["institute_id"]:
                raise AttendanceInvalidResponseError(
                    "Attendance batch response identity does not match local device_config"
                )

            results = data.get("results")
            if not isinstance(results, list):
                raise AttendanceInvalidResponseError("Attendance batch response missing 'results' list")

            server_ack_utc = _parse_server_ack_timestamp(data.get("server_ack_at_utc"))

            submitted_by_id = {row["client_event_id"]: row for row in pending_rows}
            seen_ids: set[str] = set()
            validated_results: list[dict[str, Any]] = []

            for item in results:
                if not isinstance(item, dict):
                    raise AttendanceInvalidResponseError("Result entry must be a JSON object")
                cid = item.get("client_event_id")
                if not isinstance(cid, str) or not cid:
                    raise AttendanceInvalidResponseError("Result entry missing client_event_id")
                if cid not in submitted_by_id:
                    raise AttendanceInvalidResponseError(
                        f"Result contains unknown client_event_id: {cid!r}"
                    )
                if cid in seen_ids:
                    raise AttendanceInvalidResponseError(
                        f"Result contains duplicate client_event_id: {cid!r}"
                    )
                seen_ids.add(cid)

                expected_student_id = submitted_by_id[cid]["student_id"]
                if item.get("student_id") != expected_student_id:
                    raise AttendanceInvalidResponseError(
                        f"Student ID mismatch for client_event_id={cid!r}: expected {expected_student_id}, got {item.get('student_id')!r}"
                    )

                outcome = item.get("outcome")
                if outcome not in SYNCED_OUTCOMES and outcome not in TERMINAL_REJECTED_OUTCOMES:
                    raise AttendanceInvalidResponseError(
                        f"Unknown outcome {outcome!r} for client_event_id={cid!r}"
                    )

                validated_results.append(item)

            synced = 0
            terminal_rejected = 0
            retry_scheduled = 0

            for item in validated_results:
                cid = item["client_event_id"]
                outcome = item["outcome"]
                message = item.get("message")
                try:
                    if outcome in SYNCED_OUTCOMES:
                        self._local_db.mark_attendance_synced(
                            cid,
                            outcome,
                            synced_at_utc=server_ack_utc,
                            sync_outcome=outcome,
                        )
                        synced += 1
                    else:
                        reason = f"{outcome}: {message}" if isinstance(message, str) and message.strip() else outcome
                        self._local_db.mark_attendance_terminal_rejected(
                            cid,
                            reason,
                            sync_outcome=outcome,
                        )
                        terminal_rejected += 1
                except sqlite3.Error as exc:
                    raise AttendanceLocalDatabaseError(
                        f"Failed to persist result for client_event_id={cid!r}: {exc}"
                    ) from exc

            missing_rows = [row for row in pending_rows if row["client_event_id"] not in seen_ids]
            if missing_rows:
                try:
                    retry_scheduled = self._schedule_batch_retries(
                        missing_rows, now_utc=now_utc, reason="MISSING_RESULT"
                    )
                except sqlite3.Error as exc:
                    raise AttendanceLocalDatabaseError(
                        f"Failed to schedule retry for missing results: {exc}"
                    ) from exc

            counts = self._get_queue_counts(now_iso)
            logger.info(
                "Attendance batch sync complete: received=%d synced=%d terminal_rejected=%d retry_scheduled=%d still_pending=%d",
                len(pending_rows),
                synced,
                terminal_rejected,
                retry_scheduled,
                counts["PENDING"],
            )
            return {
                "received": len(pending_rows),
                "synced": synced,
                "terminal_rejected": terminal_rejected,
                "retry_scheduled": retry_scheduled,
                "still_pending": counts["PENDING"],
            }
        finally:
            pass
