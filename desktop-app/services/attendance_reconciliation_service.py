import logging
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import requests
from config import BASE_URL
from services.attendance_sync_service import (
    HttpTransport,
    MAX_BATCH_SIZE,
    RequestsTransport,
    SYNCED_OUTCOMES,
    TERMINAL_REJECTED_OUTCOMES,
    _default_utc_now,
    _extract_error_detail,
    _infer_denied_status,
    _parse_server_ack_timestamp,
)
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

RECONCILE_KNOWN_OUTCOMES = SYNCED_OUTCOMES | TERMINAL_REJECTED_OUTCOMES
DEFAULT_RECONCILE_SKEW_SECONDS = 60


class ReconciliationError(Exception):
    """Base exception for desktop PITR attendance reconciliation."""


class ReconciliationInProgressError(ReconciliationError):
    """Raised when reconciliation is already running in this process."""


class ReconciliationNetworkError(ReconciliationError):
    """Raised on transient network or 5xx/429 failure during reconciliation."""


class ReconciliationAuthenticationError(ReconciliationError):
    """Raised on 401/403 authentication or device authorization failure."""


class ReconciliationInvalidResponseError(ReconciliationError):
    """Raised when the backend reconciliation response is malformed or inconsistent."""


class ReconciliationPausedError(ReconciliationError):
    """Raised when reconciliation is paused (expired window or generation mismatch)."""


class AttendanceReconciliationService:
    """Bounded, resumable PITR attendance reconciliation client for POST /device/attendance/reconcile."""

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
        skew_seconds: int = DEFAULT_RECONCILE_SKEW_SECONDS,
    ) -> None:
        self._local_db = local_db
        self._auth_service = auth_service
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or RequestsTransport()
        self._clock_utc = clock_utc
        self._timeout = timeout
        self._reconcile_lock = threading.Lock()
        self._sync_gate: SyncTransitionGate = sync_gate or local_db.sync_gate
        self._skew_seconds = int(skew_seconds)

    def get_reconciliation_status(self) -> dict[str, Any]:
        state = self._local_db.get_reconciliation_state()
        if state is None:
            return {
                "in_progress": self._reconcile_lock.locked(),
                "active": False,
                "recovery_generation": None,
                "completed": False,
                "events_checked": 0,
                "events_restored": 0,
                "events_already_present": 0,
                "events_admin_review": 0,
                "last_checked_seq": 0,
                "upper_bound_seq": None,
                "last_error": None,
            }
        has_gen = bool(state.get("active_recovery_generation"))
        completed = bool(state.get("completed"))
        return {
            "in_progress": self._reconcile_lock.locked(),
            "active": has_gen and not completed,
            "recovery_generation": state.get("active_recovery_generation"),
            "recovery_point_utc": state.get("recovery_point_utc"),
            "replay_window_until_utc": state.get("replay_window_until_utc"),
            "completed": completed,
            "events_checked": int(state.get("events_checked") or 0),
            "events_restored": int(state.get("events_restored") or 0),
            "events_already_present": int(state.get("events_already_present") or 0),
            "events_admin_review": int(state.get("events_admin_review") or 0),
            "last_checked_seq": int(state.get("last_checked_seq") or 0),
            "upper_bound_seq": state.get("upper_bound_seq"),
            "last_error": state.get("last_error"),
        }

    def reconcile_from_device_me(
        self,
        me_payload: dict[str, Any],
        *,
        batch_size: int = MAX_BATCH_SIZE,
    ) -> dict[str, Any]:
        """Run bounded reconciliation if /device/me reports an active recovery generation."""
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not (1 <= batch_size <= MAX_BATCH_SIZE)
        ):
            raise ValueError(f"batch_size must be an integer between 1 and {MAX_BATCH_SIZE}")

        if me_payload.get("recovery_status") != "active":
            return {"status": "inactive", "state": self._local_db.get_reconciliation_state()}

        gen = me_payload.get("recovery_generation")
        rp_raw = me_payload.get("recovery_point_utc")
        rw_raw = me_payload.get("replay_window_until_utc")
        if not isinstance(gen, str) or not gen.strip() or not isinstance(rp_raw, str) or not isinstance(rw_raw, str):
            return {"status": "inactive", "state": self._local_db.get_reconciliation_state()}

        with self._sync_gate.sync_session():
            if not self._reconcile_lock.acquire(blocking=False):
                raise ReconciliationInProgressError("Attendance reconciliation is already in progress")
            try:
                return self._reconcile_locked(
                    recovery_generation=gen.strip(),
                    recovery_point_utc=rp_raw.strip(),
                    replay_window_until_utc=rw_raw.strip(),
                    batch_size=batch_size,
                )
            finally:
                self._reconcile_lock.release()

    def _get_token_mapped(self) -> str:
        try:
            return self._auth_service.get_valid_token()
        except DeviceNetworkError as exc:
            raise ReconciliationNetworkError(str(exc)) from exc
        except (DeviceInvalidCredentialsError, DeviceAccessDeniedError, DeviceAuthError) as exc:
            raise ReconciliationAuthenticationError(str(exc)) from exc

    def _record_error_safely(self, msg: str) -> None:
        try:
            self._local_db.record_reconciliation_error(msg)
        except sqlite3.Error:
            pass

    def _reconcile_locked(
        self,
        *,
        recovery_generation: str,
        recovery_point_utc: str,
        replay_window_until_utc: str,
        batch_size: int,
    ) -> dict[str, Any]:
        config = self._local_db.load_device_config()
        if config is None:
            raise ReconciliationAuthenticationError("Local device configuration is missing")

        state = self._local_db.start_or_resume_reconciliation(
            recovery_generation=recovery_generation,
            recovery_point_utc=recovery_point_utc,
            replay_window_until_utc=replay_window_until_utc,
        )
        if state["completed"]:
            return {"status": "completed", "state": state}

        rw_dt = datetime.fromisoformat(replay_window_until_utc.replace("Z", "+00:00"))
        if rw_dt.tzinfo is None or rw_dt.utcoffset() is None:
            raise ReconciliationInvalidResponseError("replay_window_until_utc must be timezone-aware")

        url = f"{self._base_url}/device/attendance/reconcile"

        while not state["completed"]:
            now_utc = self._clock_utc().astimezone(timezone.utc)
            if now_utc > rw_dt.astimezone(timezone.utc):
                msg = "Recovery replay window has expired"
                self._record_error_safely(msg)
                return {"status": "expired", "state": self._local_db.get_reconciliation_state()}

            upper_bound = int(state["upper_bound_seq"] or 0)
            after_seq = int(state["last_checked_seq"] or 0)

            candidates, scanned_max_seq = self._local_db.get_reconciliation_batch(
                after_seq=after_seq,
                upper_bound_seq=upper_bound,
                recovery_point_utc=state["recovery_point_utc"],
                skew_seconds=self._skew_seconds,
                limit=batch_size,
            )

            if not candidates:
                final_seq = max(after_seq, scanned_max_seq, upper_bound)
                state = self._local_db.apply_reconciliation_batch_atomically(
                    recovery_generation=recovery_generation,
                    results=[],
                    new_last_checked_seq=final_seq,
                    server_ack_at_utc=None,
                    completed=True,
                )
                break

            events_payload: list[dict[str, Any]] = []
            for row in candidates:
                evt: dict[str, Any] = {
                    "client_event_id": row["client_event_id"],
                    "student_id": row["student_id"],
                    "device_event_time": row["device_event_time_utc"],
                }
                if row["confidence_score"] is not None:
                    evt["confidence_score"] = row["confidence_score"]
                events_payload.append(evt)

            try:
                token = self._get_token_mapped()
            except ReconciliationNetworkError as exc:
                self._record_error_safely(str(exc))
                raise

            response = None
            for attempt in range(2):
                headers = {"Authorization": f"Bearer {token}"}
                try:
                    response = self._transport.request(
                        "POST",
                        url,
                        json={
                            "recovery_generation": recovery_generation,
                            "events": events_payload,
                        },
                        headers=headers,
                        timeout=self._timeout,
                    )
                except requests.RequestException as exc:
                    msg = f"Network error during reconciliation: {exc}"
                    self._record_error_safely(msg)
                    raise ReconciliationNetworkError(msg) from exc

                status_code = getattr(response, "status_code", None)
                if status_code == 401:
                    self._auth_service.clear_token()
                    if attempt == 0:
                        token = self._get_token_mapped()
                        continue
                    msg = _extract_error_detail(response)
                    self._record_error_safely(msg)
                    raise ReconciliationAuthenticationError(msg)

                if status_code == 403:
                    detail = _extract_error_detail(response)
                    self._auth_service.clear_token()
                    try:
                        self._local_db.update_device_status(_infer_denied_status(detail))
                    except sqlite3.Error:
                        pass
                    self._record_error_safely(detail)
                    raise ReconciliationAuthenticationError(detail)

                if status_code == 409:
                    detail = _extract_error_detail(response)
                    self._record_error_safely(detail)
                    raise ReconciliationPausedError(detail)

                if status_code == 429 or (isinstance(status_code, int) and 500 <= status_code < 600):
                    msg = f"Retryable server error HTTP {status_code}: {_extract_error_detail(response)}"
                    self._record_error_safely(msg)
                    raise ReconciliationNetworkError(msg)

                if status_code != 200:
                    msg = f"Unexpected HTTP {status_code} from reconciliation endpoint: {_extract_error_detail(response)}"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)
                break

            assert response is not None
            try:
                data = response.json()
            except Exception as exc:
                msg = "Reconciliation response is not valid JSON"
                self._record_error_safely(msg)
                raise ReconciliationInvalidResponseError(msg) from exc

            if not isinstance(data, dict):
                msg = "Reconciliation response must be a JSON object"
                self._record_error_safely(msg)
                raise ReconciliationInvalidResponseError(msg)

            if (
                data.get("device_id") != config["device_id"]
                or data.get("institute_id") != config["institute_id"]
                or data.get("recovery_generation") != recovery_generation
            ):
                msg = "Reconciliation response identity or generation mismatch"
                self._record_error_safely(msg)
                raise ReconciliationInvalidResponseError(msg)

            results = data.get("results")
            if not isinstance(results, list):
                msg = "Reconciliation response missing 'results' list"
                self._record_error_safely(msg)
                raise ReconciliationInvalidResponseError(msg)

            submitted_by_id = {row["client_event_id"]: row for row in candidates}
            seen_ids: set[str] = set()
            validated_results: list[dict[str, Any]] = []

            for item in results:
                if not isinstance(item, dict):
                    msg = "Reconciliation result entry must be a JSON object"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)
                cid = item.get("client_event_id")
                if not isinstance(cid, str) or cid not in submitted_by_id:
                    msg = f"Unexpected or missing client_event_id in reconciliation result: {cid!r}"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)
                if cid in seen_ids:
                    msg = f"Duplicate client_event_id in reconciliation result: {cid!r}"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)
                seen_ids.add(cid)

                expected_student_id = submitted_by_id[cid]["student_id"]
                if item.get("student_id") != expected_student_id:
                    msg = f"Student ID mismatch in reconciliation result for {cid!r}"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)

                outcome = item.get("outcome")
                if outcome not in RECONCILE_KNOWN_OUTCOMES:
                    msg = f"Unknown outcome {outcome!r} in reconciliation result for {cid!r}"
                    self._record_error_safely(msg)
                    raise ReconciliationInvalidResponseError(msg)

                validated_results.append(item)

            if len(seen_ids) != len(submitted_by_id):
                msg = "Partial reconciliation response: missing results for submitted events"
                self._record_error_safely(msg)
                raise ReconciliationInvalidResponseError(msg)

            server_ack_utc = _parse_server_ack_timestamp(data.get("server_ack_at_utc"))
            is_completed = scanned_max_seq >= upper_bound
            state = self._local_db.apply_reconciliation_batch_atomically(
                recovery_generation=recovery_generation,
                results=validated_results,
                new_last_checked_seq=scanned_max_seq,
                server_ack_at_utc=server_ack_utc,
                completed=is_completed,
            )

        return {"status": "completed", "state": state}
