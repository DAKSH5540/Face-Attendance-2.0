"""Local SQLite storage for desktop face embeddings, sync cursors, and attendance queue.

Security note:
Standard Python sqlite3 does NOT encrypt the database file as a whole.
- Plaintext metadata: device_config, sync_state, attendance_queue columns
  (client_event_id, student_id, device_event_time_utc, confidence_score, sync_status),
  and student_id / embedding_id / model_version columns.
- Encrypted at rest (AES-256-GCM with per-record 96-bit nonce and AAD):
  encrypted_embedding blobs in active_embeddings and snapshot_staging.
- The 256-bit AES-GCM key is stored exclusively in the OS CredentialStore and is never
  persisted in SQLite.
"""

import json
import os
import platform
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from services.sync_gate import SyncTransitionGate

VALID_SYNC_STATUSES = ("PENDING", "SYNCED", "TERMINAL_REJECTED")
_NONCE_LEN = 12


class IdentityTransitionError(RuntimeError):
    """Raised when changing device/institute identity cannot safely proceed."""


class PendingAttendanceBlockingTransitionError(IdentityTransitionError):
    """Raised when pending attendance records block an institute/device identity change."""


def get_default_app_data_dir(app_name: str = "FaceAttendance") -> Path:
    """Return an OS-appropriate per-user application data directory."""
    system = platform.system()
    if system == "Darwin":
        base = Path.home() / "Library" / "Application Support" / app_name
    elif system == "Windows":
        local_app_data = os.getenv("LOCALAPPDATA")
        root = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        base = root / app_name
    else:
        xdg = os.getenv("XDG_DATA_HOME")
        root = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        base = root / app_name.lower()
    base.mkdir(parents=True, exist_ok=True)
    _restrict_path_permissions(base, is_dir=True)
    return base


def _restrict_path_permissions(path: Path, *, is_dir: bool = False) -> None:
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class LocalDatabase:
    """SQLite WAL-mode local store with AES-256-GCM embedding encryption."""

    def __init__(
        self,
        db_path: Path,
        encryption_key: bytes,
        sync_gate: Optional[SyncTransitionGate] = None,
    ) -> None:
        if not isinstance(encryption_key, (bytes, bytearray)) or len(encryption_key) != 32:
            raise ValueError("encryption_key must be exactly 32 bytes (256 bits)")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _restrict_path_permissions(self.db_path.parent, is_dir=True)
        self._aesgcm = AESGCM(bytes(encryption_key))
        self.sync_gate: SyncTransitionGate = sync_gate or SyncTransitionGate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._restrict_db_files()
        return conn

    def _restrict_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            _restrict_path_permissions(p, is_dir=False)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._restrict_db_files()
            conn.close()

    def initialize(self) -> None:
        """Create schema and indexes if they do not exist."""
        with self._transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    institute_slug TEXT NOT NULL,
                    institute_id INTEGER NOT NULL,
                    device_id INTEGER NOT NULL,
                    device_identifier TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    device_status TEXT NOT NULL,
                    last_sync_at TEXT,
                    last_authorized_at TEXT,
                    last_seen_utc TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(device_config)").fetchall()
            }
            if "last_authorized_at" not in existing_cols:
                conn.execute("ALTER TABLE device_config ADD COLUMN last_authorized_at TEXT")
            if "last_seen_utc" not in existing_cols:
                conn.execute("ALTER TABLE device_config ADD COLUMN last_seen_utc TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_state (
                    model_version TEXT PRIMARY KEY,
                    last_cursor INTEGER NOT NULL DEFAULT 0,
                    snapshot_in_progress INTEGER NOT NULL DEFAULT 0,
                    snapshot_cursor INTEGER,
                    after_student_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Single-model-version PK (student_id); to support multiple simultaneous
            # model versions later, change to PRIMARY KEY (student_id, model_version).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_embeddings (
                    student_id INTEGER PRIMARY KEY,
                    embedding_id INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    encrypted_embedding BLOB NOT NULL,
                    updated_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS snapshot_staging (
                    student_id INTEGER PRIMARY KEY,
                    embedding_id INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    encrypted_embedding BLOB NOT NULL,
                    updated_at TEXT
                )
                """
            )
            self._migrate_attendance_queue(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reconciliation_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_recovery_generation TEXT,
                    recovery_point_utc TEXT,
                    replay_window_until_utc TEXT,
                    last_checked_seq INTEGER NOT NULL DEFAULT 0,
                    upper_bound_seq INTEGER,
                    completed INTEGER NOT NULL DEFAULT 0,
                    events_checked INTEGER NOT NULL DEFAULT 0,
                    events_restored INTEGER NOT NULL DEFAULT 0,
                    events_already_present INTEGER NOT NULL DEFAULT 0,
                    events_admin_review INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    updated_at_utc TEXT
                )
                """
            )
            rec_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(reconciliation_state)").fetchall()
            }
            for col_name, col_def in (
                ("events_checked", "INTEGER NOT NULL DEFAULT 0"),
                ("events_restored", "INTEGER NOT NULL DEFAULT 0"),
                ("events_already_present", "INTEGER NOT NULL DEFAULT 0"),
                ("events_admin_review", "INTEGER NOT NULL DEFAULT 0"),
                ("last_error", "TEXT"),
            ):
                if col_name not in rec_cols:
                    conn.execute(
                        f"ALTER TABLE reconciliation_state ADD COLUMN {col_name} {col_def}"
                    )
            conn.execute(
                """
                INSERT OR IGNORE INTO reconciliation_state (
                    id, last_checked_seq, completed
                ) VALUES (1, 0, 0)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS student_metadata (
                    student_id INTEGER PRIMARY KEY,
                    encrypted_metadata BLOB NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS student_metadata_staging (
                    student_id INTEGER PRIMARY KEY,
                    encrypted_metadata BLOB NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS student_sync_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_cursor INTEGER NOT NULL DEFAULT 0,
                    snapshot_in_progress INTEGER NOT NULL DEFAULT 0,
                    snapshot_cursor INTEGER,
                    after_student_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _migrate_attendance_queue(self, conn: sqlite3.Connection) -> None:
        """Create or transactionally migrate attendance_queue to include local_seq and ack fields."""
        table_exists = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'attendance_queue'
            """
        ).fetchone()

        if table_exists is None:
            conn.execute(
                """
                CREATE TABLE attendance_queue (
                    local_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_event_id TEXT NOT NULL UNIQUE,
                    student_id INTEGER NOT NULL,
                    device_event_time_utc TEXT NOT NULL,
                    confidence_score REAL,
                    sync_status TEXT NOT NULL CHECK (sync_status IN ('PENDING', 'SYNCED', 'TERMINAL_REJECTED')),
                    server_outcome TEXT,
                    synced_at_utc TEXT,
                    sync_outcome TEXT,
                    admin_review_required INTEGER NOT NULL DEFAULT 0,
                    reconcile_outcome TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
        else:
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(attendance_queue)").fetchall()
            }
            if "local_seq" not in existing_cols:
                conn.execute("DROP TABLE IF EXISTS attendance_queue_v2")
                conn.execute(
                    """
                    CREATE TABLE attendance_queue_v2 (
                        local_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        client_event_id TEXT NOT NULL UNIQUE,
                        student_id INTEGER NOT NULL,
                        device_event_time_utc TEXT NOT NULL,
                        confidence_score REAL,
                        sync_status TEXT NOT NULL CHECK (sync_status IN ('PENDING', 'SYNCED', 'TERMINAL_REJECTED')),
                        server_outcome TEXT,
                        synced_at_utc TEXT,
                        sync_outcome TEXT,
                        admin_review_required INTEGER NOT NULL DEFAULT 0,
                        reconcile_outcome TEXT,
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        next_retry_at TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                synced_at_expr = (
                    "synced_at_utc" if "synced_at_utc" in existing_cols else "NULL"
                )
                sync_outcome_expr = (
                    "COALESCE(sync_outcome, CASE WHEN sync_status IN ('SYNCED', 'TERMINAL_REJECTED') THEN server_outcome ELSE NULL END)"
                    if "sync_outcome" in existing_cols
                    else "CASE WHEN sync_status IN ('SYNCED', 'TERMINAL_REJECTED') THEN server_outcome ELSE NULL END"
                )
                conn.execute(
                    f"""
                    INSERT INTO attendance_queue_v2 (
                        client_event_id,
                        student_id,
                        device_event_time_utc,
                        confidence_score,
                        sync_status,
                        server_outcome,
                        synced_at_utc,
                        sync_outcome,
                        retry_count,
                        next_retry_at,
                        created_at
                    )
                    SELECT
                        client_event_id,
                        student_id,
                        device_event_time_utc,
                        confidence_score,
                        sync_status,
                        server_outcome,
                        {synced_at_expr},
                        {sync_outcome_expr},
                        retry_count,
                        next_retry_at,
                        created_at
                    FROM attendance_queue
                    ORDER BY created_at ASC, rowid ASC
                    """
                )
                conn.execute("DROP TABLE attendance_queue")
                conn.execute("ALTER TABLE attendance_queue_v2 RENAME TO attendance_queue")
            else:
                if "synced_at_utc" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE attendance_queue ADD COLUMN synced_at_utc TEXT"
                    )
                if "sync_outcome" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE attendance_queue ADD COLUMN sync_outcome TEXT"
                    )
                if "admin_review_required" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE attendance_queue ADD COLUMN admin_review_required INTEGER NOT NULL DEFAULT 0"
                    )
                if "reconcile_outcome" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE attendance_queue ADD COLUMN reconcile_outcome TEXT"
                    )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_attendance_queue_status_retry
            ON attendance_queue (sync_status, next_retry_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_attendance_queue_student_created
            ON attendance_queue (student_id, created_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_attendance_queue_sync_status_seq
            ON attendance_queue (sync_status, local_seq)
            """
        )

    def encrypt_embedding(
        self, student_id: int, model_version: str, embedding_str: str
    ) -> bytes:
        nonce = secrets.token_bytes(_NONCE_LEN)
        aad = f"{student_id}:{model_version}".encode("utf-8")
        ct = self._aesgcm.encrypt(nonce, embedding_str.encode("utf-8"), aad)
        return nonce + ct

    def decrypt_embedding(
        self, student_id: int, model_version: str, blob: bytes
    ) -> str:
        if len(blob) <= _NONCE_LEN:
            raise InvalidTag("Ciphertext blob too short")
        nonce = blob[:_NONCE_LEN]
        ct = blob[_NONCE_LEN:]
        aad = f"{student_id}:{model_version}".encode("utf-8")
        pt = self._aesgcm.decrypt(nonce, ct, aad)
        return pt.decode("utf-8")

    # ── Student Metadata Encryption & Storage ──────────────────────────────────

    @staticmethod
    def _validate_student_metadata_fields(
        *,
        student_id: int,
        student_name: str,
        roll_number: str,
        class_name: str,
        section_name: str,
        student_status: str,
    ) -> dict:
        if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
            raise ValueError("student_id must be a positive integer")
        if student_status != "ACTIVE":
            raise ValueError(f"Only ACTIVE student metadata can be cached, got {student_status!r}")
        cleaned = {}
        for key, val in (
            ("student_name", student_name),
            ("roll_number", roll_number),
            ("class_name", class_name),
            ("section_name", section_name),
        ):
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{key} must be a non-empty string")
            cleaned[key] = val.strip()
        return {
            "student_id": student_id,
            **cleaned,
            "student_status": "ACTIVE",
        }

    def encrypt_student_metadata(self, student_id: int, metadata: dict) -> bytes:
        payload = self._validate_student_metadata_fields(
            student_id=student_id,
            student_name=metadata.get("student_name", ""),
            roll_number=metadata.get("roll_number", ""),
            class_name=metadata.get("class_name", ""),
            section_name=metadata.get("section_name", ""),
            student_status=metadata.get("student_status", ""),
        )
        nonce = secrets.token_bytes(_NONCE_LEN)
        aad = f"student_meta:{student_id}".encode("utf-8")
        pt = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ct = self._aesgcm.encrypt(nonce, pt, aad)
        return nonce + ct

    def decrypt_student_metadata(self, student_id: int, blob: bytes) -> dict:
        if len(blob) <= _NONCE_LEN:
            raise InvalidTag("Ciphertext blob too short")
        nonce = blob[:_NONCE_LEN]
        ct = blob[_NONCE_LEN:]
        aad = f"student_meta:{student_id}".encode("utf-8")
        pt = self._aesgcm.decrypt(nonce, ct, aad)
        data = json.loads(pt.decode("utf-8"))
        if not isinstance(data, dict) or data.get("student_id") != student_id:
            raise ValueError("Decrypted student metadata has mismatched student_id")
        return data

    def upsert_student_metadata_staging(
        self,
        *,
        student_id: int,
        student_name: str,
        roll_number: str,
        class_name: str,
        section_name: str,
        student_status: str = "ACTIVE",
    ) -> None:
        blob = self.encrypt_student_metadata(
            student_id,
            {
                "student_name": student_name,
                "roll_number": roll_number,
                "class_name": class_name,
                "section_name": section_name,
                "student_status": student_status,
            },
        )
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO student_metadata_staging (student_id, encrypted_metadata, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(student_id) DO UPDATE SET
                    encrypted_metadata = excluded.encrypted_metadata,
                    updated_at = excluded.updated_at
                """,
                (student_id, blob, now),
            )

    def clear_student_metadata_staging(self) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM student_metadata_staging")

    def commit_student_snapshot_atomically(self, snapshot_cursor: int) -> None:
        if isinstance(snapshot_cursor, bool) or not isinstance(snapshot_cursor, int) or snapshot_cursor < 0:
            raise ValueError("snapshot_cursor must be a non-negative integer")
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute("DELETE FROM student_metadata")
            conn.execute(
                """
                INSERT INTO student_metadata (student_id, encrypted_metadata, updated_at)
                SELECT student_id, encrypted_metadata, updated_at
                FROM student_metadata_staging
                """
            )
            conn.execute("DELETE FROM student_metadata_staging")
            conn.execute(
                """
                INSERT INTO student_sync_state (
                    id, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                ) VALUES (1, ?, 0, NULL, 0, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    snapshot_in_progress = 0,
                    snapshot_cursor = NULL,
                    after_student_id = 0,
                    updated_at = excluded.updated_at
                """,
                (snapshot_cursor, now),
            )

    def get_student_sync_state(self) -> Optional[dict]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM student_sync_state WHERE id = 1").fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def update_student_sync_state(
        self,
        last_cursor: int,
        *,
        snapshot_in_progress: bool = False,
        snapshot_cursor: Optional[int] = None,
        after_student_id: int = 0,
    ) -> None:
        if isinstance(last_cursor, bool) or not isinstance(last_cursor, int) or last_cursor < 0:
            raise ValueError("last_cursor must be a non-negative integer")
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO student_sync_state (
                    id, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    snapshot_in_progress = excluded.snapshot_in_progress,
                    snapshot_cursor = excluded.snapshot_cursor,
                    after_student_id = excluded.after_student_id,
                    updated_at = excluded.updated_at
                """,
                (
                    last_cursor,
                    1 if snapshot_in_progress else 0,
                    snapshot_cursor,
                    after_student_id,
                    now,
                ),
            )

    def apply_student_changes_atomically(
        self,
        changes: list[dict],
        next_cursor: int,
    ) -> None:
        if isinstance(next_cursor, bool) or not isinstance(next_cursor, int) or next_cursor < 0:
            raise ValueError("next_cursor must be a non-negative integer")
        if not isinstance(changes, list):
            raise ValueError("changes must be a list")

        now = _utc_now_iso()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT last_cursor FROM student_sync_state WHERE id = 1"
            ).fetchone()
            current_cursor = int(row["last_cursor"]) if row is not None else 0

            if next_cursor < current_cursor:
                raise ValueError(
                    f"next_cursor ({next_cursor}) cannot be less than current cursor ({current_cursor})"
                )

            prev_change_id = current_cursor
            for idx, change in enumerate(changes):
                if not isinstance(change, dict):
                    raise ValueError(f"change at index {idx} must be a dict")

                change_id = change.get("change_id")
                if isinstance(change_id, bool) or not isinstance(change_id, int):
                    raise ValueError(f"change at index {idx} has invalid change_id")
                if change_id <= prev_change_id:
                    raise ValueError(
                        f"change_id ({change_id}) at index {idx} must be strictly greater than {prev_change_id}"
                    )
                if change_id > next_cursor:
                    raise ValueError(
                        f"change_id ({change_id}) at index {idx} exceeds next_cursor ({next_cursor})"
                    )

                student_id = change.get("student_id")
                if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
                    raise ValueError(f"change at index {idx} has invalid student_id")

                change_type = change.get("change_type")
                if change_type == "UPSERT":
                    blob = self.encrypt_student_metadata(student_id, change)
                    conn.execute(
                        """
                        INSERT INTO student_metadata (student_id, encrypted_metadata, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(student_id) DO UPDATE SET
                            encrypted_metadata = excluded.encrypted_metadata,
                            updated_at = excluded.updated_at
                        """,
                        (student_id, blob, now),
                    )
                elif change_type == "DELETE":
                    conn.execute(
                        "DELETE FROM student_metadata WHERE student_id = ?",
                        (student_id,),
                    )
                else:
                    raise ValueError(f"Unsupported change_type at index {idx}: {change_type!r}")

                prev_change_id = change_id

            conn.execute(
                """
                INSERT INTO student_sync_state (
                    id, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                ) VALUES (1, ?, 0, NULL, 0, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    updated_at = excluded.updated_at
                """,
                (next_cursor, now),
            )

    def get_student_metadata(self, student_id: int) -> Optional[dict]:
        if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT student_id, encrypted_metadata, updated_at FROM student_metadata WHERE student_id = ?",
                (student_id,),
            ).fetchone()
            if row is None:
                return None
            meta = self.decrypt_student_metadata(row["student_id"], row["encrypted_metadata"])
            meta["updated_at"] = row["updated_at"]
            return meta
        finally:
            conn.close()

    def get_all_active_student_metadata(self) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT student_id, encrypted_metadata, updated_at FROM student_metadata ORDER BY student_id ASC"
            ).fetchall()
            result = []
            for row in rows:
                meta = self.decrypt_student_metadata(row["student_id"], row["encrypted_metadata"])
                meta["updated_at"] = row["updated_at"]
                result.append(meta)
            return result
        finally:
            conn.close()

    # ── Device Config ──────────────────────────────────────────────────────────

    def save_device_config(
        self,
        *,
        institute_slug: str,
        institute_id: int,
        device_id: int,
        device_identifier: str,
        device_name: str,
        timezone_name: str,
        model_version: str,
        device_status: str,
        last_sync_at: Optional[str] = None,
    ) -> None:
        now = _utc_now_iso()
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT institute_id, device_identifier FROM device_config WHERE id = 1"
            ).fetchone()
            identity_changed = existing is not None and (
                int(existing["institute_id"]) != int(institute_id)
                or str(existing["device_identifier"]) != str(device_identifier)
            )
            if identity_changed:
                pending_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM attendance_queue WHERE sync_status = 'PENDING'"
                ).fetchone()
                pending_count = int(pending_row["cnt"]) if pending_row is not None else 0
                if pending_count > 0:
                    raise PendingAttendanceBlockingTransitionError(
                        f"Cannot change device/institute identity while {pending_count} "
                        "pending attendance record(s) have not been synchronized."
                    )
                conn.execute("DELETE FROM active_embeddings")
                conn.execute("DELETE FROM snapshot_staging")
                conn.execute("DELETE FROM sync_state")
                conn.execute("DELETE FROM student_metadata")
                conn.execute("DELETE FROM student_metadata_staging")
                conn.execute("DELETE FROM student_sync_state")

            conn.execute(
                """
                INSERT INTO device_config (
                    id, institute_slug, institute_id, device_id, device_identifier,
                    device_name, timezone, model_version, device_status, last_sync_at, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    institute_slug = excluded.institute_slug,
                    institute_id = excluded.institute_id,
                    device_id = excluded.device_id,
                    device_identifier = excluded.device_identifier,
                    device_name = excluded.device_name,
                    timezone = excluded.timezone,
                    model_version = excluded.model_version,
                    device_status = excluded.device_status,
                    last_sync_at = CASE
                        WHEN device_config.institute_id != excluded.institute_id
                          OR device_config.device_identifier != excluded.device_identifier
                        THEN excluded.last_sync_at
                        ELSE COALESCE(excluded.last_sync_at, device_config.last_sync_at)
                    END,
                    last_authorized_at = CASE
                        WHEN device_config.institute_id != excluded.institute_id
                          OR device_config.device_identifier != excluded.device_identifier
                        THEN NULL
                        ELSE device_config.last_authorized_at
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    institute_slug,
                    institute_id,
                    device_id,
                    device_identifier,
                    device_name,
                    timezone_name,
                    model_version,
                    device_status,
                    last_sync_at,
                    now,
                ),
            )

    def load_device_config(self) -> Optional[dict]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM device_config WHERE id = 1").fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def update_device_status(
        self,
        device_status: str,
        last_sync_at: Optional[str] = None,
    ) -> None:
        if not isinstance(device_status, str) or not device_status.strip():
            raise ValueError("device_status must be a non-empty string")
        cleaned_status = device_status.strip()

        if last_sync_at is not None and (
            not isinstance(last_sync_at, str) or not last_sync_at.strip()
        ):
            raise ValueError("last_sync_at must be a non-empty string when provided")
        cleaned_last_sync_at = last_sync_at.strip() if last_sync_at is not None else None

        now = _utc_now_iso()
        with self._transaction() as conn:
            cur = conn.execute(
                """
                UPDATE device_config
                SET device_status = ?,
                    last_sync_at = COALESCE(?, last_sync_at),
                    updated_at = ?
                WHERE id = 1
                """,
                (cleaned_status, cleaned_last_sync_at, now),
            )
            if cur.rowcount == 0:
                raise RuntimeError("Device configuration has not been initialized")

    def record_device_authorization(
        self,
        *,
        authorized_at_utc: str,
        reset_high_watermark: bool = False,
    ) -> None:
        if not isinstance(authorized_at_utc, str) or not authorized_at_utc.strip():
            raise ValueError("authorized_at_utc must be a non-empty ISO-8601 string")
        cleaned = authorized_at_utc.strip()
        auth_dt = datetime.fromisoformat(cleaned)
        if auth_dt.tzinfo is None:
            raise ValueError("authorized_at_utc must be timezone-aware")
        now = _utc_now_iso()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT last_seen_utc FROM device_config WHERE id = 1"
            ).fetchone()
            if row is None:
                raise RuntimeError("Device configuration has not been initialized")
            new_seen = cleaned
            if not reset_high_watermark and row["last_seen_utc"]:
                try:
                    prev_dt = datetime.fromisoformat(str(row["last_seen_utc"]))
                    if prev_dt.tzinfo is not None and prev_dt >= auth_dt:
                        new_seen = str(row["last_seen_utc"])
                except ValueError:
                    pass
            conn.execute(
                """
                UPDATE device_config
                SET last_authorized_at = ?,
                    last_seen_utc = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (cleaned, new_seen, now),
            )

    def observe_utc_timestamp(self, *, now_utc: str) -> None:
        if not isinstance(now_utc, str) or not now_utc.strip():
            raise ValueError("now_utc must be a non-empty ISO-8601 string")
        cleaned = now_utc.strip()
        obs_dt = datetime.fromisoformat(cleaned)
        if obs_dt.tzinfo is None:
            raise ValueError("now_utc must be timezone-aware")
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT last_seen_utc FROM device_config WHERE id = 1"
            ).fetchone()
            if row is None:
                return
            if row["last_seen_utc"]:
                try:
                    prev_dt = datetime.fromisoformat(str(row["last_seen_utc"]))
                    if prev_dt.tzinfo is not None and prev_dt >= obs_dt:
                        return
                except ValueError:
                    pass
            conn.execute(
                "UPDATE device_config SET last_seen_utc = ? WHERE id = 1",
                (cleaned,),
            )

    # ── Embeddings & Snapshot Staging ──────────────────────────────────────────

    def upsert_active_embedding(
        self,
        *,
        student_id: int,
        embedding_id: int,
        model_version: str,
        embedding_str: str,
        updated_at: Optional[str] = None,
    ) -> None:
        blob = self.encrypt_embedding(student_id, model_version, embedding_str)
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO active_embeddings (
                    student_id, embedding_id, model_version, encrypted_embedding, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(student_id) DO UPDATE SET
                    embedding_id = excluded.embedding_id,
                    model_version = excluded.model_version,
                    encrypted_embedding = excluded.encrypted_embedding,
                    updated_at = excluded.updated_at
                """,
                (student_id, embedding_id, model_version, blob, updated_at),
            )

    def delete_active_embedding(self, student_id: int) -> None:
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM active_embeddings WHERE student_id = ?", (student_id,)
            )

    def read_active_embeddings(self, model_version: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT student_id, embedding_id, model_version, encrypted_embedding, updated_at
                FROM active_embeddings
                WHERE model_version = ?
                ORDER BY student_id ASC
                """,
                (model_version,),
            ).fetchall()
            return [
                {
                    "student_id": r["student_id"],
                    "embedding_id": r["embedding_id"],
                    "model_version": r["model_version"],
                    "embedding": self.decrypt_embedding(
                        r["student_id"], r["model_version"], r["encrypted_embedding"]
                    ),
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def upsert_staging_embedding(
        self,
        *,
        student_id: int,
        embedding_id: int,
        model_version: str,
        embedding_str: str,
        updated_at: Optional[str] = None,
    ) -> None:
        blob = self.encrypt_embedding(student_id, model_version, embedding_str)
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO snapshot_staging (
                    student_id, embedding_id, model_version, encrypted_embedding, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(student_id) DO UPDATE SET
                    embedding_id = excluded.embedding_id,
                    model_version = excluded.model_version,
                    encrypted_embedding = excluded.encrypted_embedding,
                    updated_at = excluded.updated_at
                """,
                (student_id, embedding_id, model_version, blob, updated_at),
            )

    def clear_staging(self) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM snapshot_staging")

    def commit_snapshot_atomically(
        self, model_version: str, snapshot_cursor: int
    ) -> None:
        """Atomically swap active_embeddings from snapshot_staging and persist cursor."""
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute("DELETE FROM active_embeddings")
            conn.execute(
                """
                INSERT INTO active_embeddings (
                    student_id, embedding_id, model_version, encrypted_embedding, updated_at
                )
                SELECT student_id, embedding_id, model_version, encrypted_embedding, updated_at
                FROM snapshot_staging
                """
            )
            conn.execute("DELETE FROM snapshot_staging")
            conn.execute(
                """
                INSERT INTO sync_state (
                    model_version, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                ) VALUES (?, ?, 0, NULL, 0, ?)
                ON CONFLICT(model_version) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    snapshot_in_progress = 0,
                    snapshot_cursor = NULL,
                    after_student_id = 0,
                    updated_at = excluded.updated_at
                """,
                (model_version, snapshot_cursor, now),
            )

    def save_sync_cursor(
        self,
        model_version: str,
        last_cursor: int,
        *,
        snapshot_in_progress: bool = False,
        snapshot_cursor: Optional[int] = None,
        after_student_id: int = 0,
    ) -> None:
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    model_version, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_version) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    snapshot_in_progress = excluded.snapshot_in_progress,
                    snapshot_cursor = excluded.snapshot_cursor,
                    after_student_id = excluded.after_student_id,
                    updated_at = excluded.updated_at
                """,
                (
                    model_version,
                    last_cursor,
                    1 if snapshot_in_progress else 0,
                    snapshot_cursor,
                    after_student_id,
                    now,
                ),
            )

    def get_sync_state(self, model_version: str) -> Optional[dict]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sync_state WHERE model_version = ?", (model_version,)
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def apply_embedding_changes_atomically(
        self,
        model_version: str,
        changes: list[dict],
        next_cursor: int,
    ) -> None:
        if not isinstance(model_version, str) or not model_version.strip():
            raise ValueError("model_version must be a non-empty string")
        if isinstance(next_cursor, bool) or not isinstance(next_cursor, int) or next_cursor < 0:
            raise ValueError("next_cursor must be a non-negative integer")
        if not isinstance(changes, list):
            raise ValueError("changes must be a list")

        now = _utc_now_iso()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT last_cursor FROM sync_state WHERE model_version = ?",
                (model_version,),
            ).fetchone()
            current_cursor = int(row["last_cursor"]) if row is not None else 0

            if next_cursor < current_cursor:
                raise ValueError(
                    f"next_cursor ({next_cursor}) cannot be less than current cursor ({current_cursor})"
                )

            prev_change_id = current_cursor
            for idx, change in enumerate(changes):
                if not isinstance(change, dict):
                    raise ValueError(f"change at index {idx} must be a dict")

                change_id = change.get("change_id")
                if isinstance(change_id, bool) or not isinstance(change_id, int):
                    raise ValueError(f"change at index {idx} has invalid change_id")
                if change_id <= prev_change_id:
                    raise ValueError(
                        f"change_id ({change_id}) at index {idx} must be strictly greater than {prev_change_id}"
                    )
                if change_id > next_cursor:
                    raise ValueError(
                        f"change_id ({change_id}) at index {idx} exceeds next_cursor ({next_cursor})"
                    )

                change_model_version = change.get("model_version")
                if change_model_version != model_version:
                    raise ValueError(
                        f"change at index {idx} has mismatched model_version: {change_model_version!r} != {model_version!r}"
                    )

                change_type = change.get("change_type")
                student_id = change.get("student_id")
                if isinstance(student_id, bool) or not isinstance(student_id, int) or student_id <= 0:
                    raise ValueError(f"change at index {idx} has invalid student_id")

                if change_type == "UPSERT":
                    embedding_id = change.get("embedding_id")
                    if (
                        isinstance(embedding_id, bool)
                        or not isinstance(embedding_id, int)
                        or embedding_id <= 0
                    ):
                        raise ValueError(f"UPSERT change at index {idx} requires positive integer embedding_id")

                    embedding_str = change.get("embedding")
                    if not isinstance(embedding_str, str) or not embedding_str.strip():
                        raise ValueError(f"UPSERT change at index {idx} requires non-empty embedding string")

                    encrypted_blob = self.encrypt_embedding(student_id, model_version, embedding_str)
                    conn.execute(
                        """
                        INSERT INTO active_embeddings (
                            student_id, embedding_id, model_version, encrypted_embedding, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(student_id) DO UPDATE SET
                            embedding_id = excluded.embedding_id,
                            model_version = excluded.model_version,
                            encrypted_embedding = excluded.encrypted_embedding,
                            updated_at = excluded.updated_at
                        """,
                        (student_id, embedding_id, model_version, encrypted_blob, now),
                    )
                elif change_type == "DELETE":
                    conn.execute(
                        "DELETE FROM active_embeddings WHERE student_id = ?",
                        (student_id,),
                    )
                else:
                    raise ValueError(f"Unsupported change_type at index {idx}: {change_type!r}")

                prev_change_id = change_id

            conn.execute(
                """
                INSERT INTO sync_state (
                    model_version, last_cursor, snapshot_in_progress, snapshot_cursor, after_student_id, updated_at
                )
                VALUES (?, ?, 0, NULL, 0, ?)
                ON CONFLICT(model_version) DO UPDATE SET
                    last_cursor = excluded.last_cursor,
                    updated_at = excluded.updated_at
                """,
                (model_version, next_cursor, now),
            )

    # ── Attendance Queue ───────────────────────────────────────────────────────

    def enqueue_attendance(
        self,
        *,
        student_id: int,
        device_event_time_utc: str,
        confidence_score: Optional[float] = None,
        client_event_id: Optional[str] = None,
    ) -> str:
        event_id = client_event_id or str(uuid.uuid4())
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO attendance_queue (
                    client_event_id, student_id, device_event_time_utc, confidence_score,
                    sync_status, server_outcome, retry_count, next_retry_at, created_at
                ) VALUES (?, ?, ?, ?, 'PENDING', NULL, 0, NULL, ?)
                """,
                (event_id, student_id, device_event_time_utc, confidence_score, now),
            )
        return event_id

    def get_pending_attendance(
        self, *, limit: int = 100, now_utc: Optional[str] = None
    ) -> list[dict]:
        ref = now_utc or _utc_now_iso()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM attendance_queue
                WHERE sync_status = 'PENDING'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (ref, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def mark_attendance_synced(
        self,
        client_event_id: str,
        server_outcome: str,
        *,
        synced_at_utc: Optional[str] = None,
        sync_outcome: Optional[str] = None,
    ) -> None:
        normalized_ack: Optional[str] = None
        if synced_at_utc is not None:
            if not isinstance(synced_at_utc, str) or not synced_at_utc.strip():
                raise ValueError("synced_at_utc must be a non-empty ISO-8601 string")
            parsed = datetime.fromisoformat(synced_at_utc.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("synced_at_utc must be timezone-aware")
            normalized_ack = parsed.astimezone(timezone.utc).isoformat()

        resolved_outcome = sync_outcome if sync_outcome is not None else server_outcome
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE attendance_queue
                SET sync_status = 'SYNCED',
                    server_outcome = ?,
                    sync_outcome = COALESCE(?, sync_outcome),
                    synced_at_utc = CASE
                        WHEN synced_at_utc IS NOT NULL AND TRIM(synced_at_utc) != '' THEN synced_at_utc
                        ELSE ?
                    END,
                    next_retry_at = NULL
                WHERE client_event_id = ?
                """,
                (server_outcome, resolved_outcome, normalized_ack, client_event_id),
            )

    def mark_attendance_terminal_rejected(
        self,
        client_event_id: str,
        server_outcome: str,
        *,
        sync_outcome: Optional[str] = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE attendance_queue
                SET sync_status = 'TERMINAL_REJECTED',
                    server_outcome = ?,
                    sync_outcome = COALESCE(?, sync_outcome),
                    next_retry_at = NULL
                WHERE client_event_id = ?
                """,
                (server_outcome, sync_outcome, client_event_id),
            )

    # ── Reconciliation Checkpoint ──────────────────────────────────────────────

    def get_reconciliation_state(self) -> Optional[dict]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def start_or_resume_reconciliation(
        self,
        *,
        recovery_generation: str,
        recovery_point_utc: str,
        replay_window_until_utc: str,
    ) -> dict:
        """Start a new reconciliation generation (capturing upper_bound_seq once) or resume existing."""
        if not isinstance(recovery_generation, str) or not recovery_generation.strip():
            raise ValueError("recovery_generation must be a non-empty string")
        gen = recovery_generation.strip()
        now = _utc_now_iso()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            if row is not None and row["active_recovery_generation"] == gen:
                return dict(row)

            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(local_seq), 0) AS max_seq FROM attendance_queue"
            ).fetchone()
            upper_bound = int(max_seq_row["max_seq"]) if max_seq_row is not None else 0

            conn.execute(
                """
                INSERT INTO reconciliation_state (
                    id,
                    active_recovery_generation,
                    recovery_point_utc,
                    replay_window_until_utc,
                    last_checked_seq,
                    upper_bound_seq,
                    completed,
                    events_checked,
                    events_restored,
                    events_already_present,
                    events_admin_review,
                    last_error,
                    updated_at_utc
                )
                VALUES (1, ?, ?, ?, 0, ?, 0, 0, 0, 0, 0, NULL, ?)
                ON CONFLICT(id) DO UPDATE SET
                    active_recovery_generation = excluded.active_recovery_generation,
                    recovery_point_utc = excluded.recovery_point_utc,
                    replay_window_until_utc = excluded.replay_window_until_utc,
                    last_checked_seq = 0,
                    upper_bound_seq = excluded.upper_bound_seq,
                    completed = 0,
                    events_checked = 0,
                    events_restored = 0,
                    events_already_present = 0,
                    events_admin_review = 0,
                    last_error = NULL,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (gen, recovery_point_utc, replay_window_until_utc, upper_bound, now),
            )
            updated = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(updated)

    def get_reconciliation_batch(
        self,
        *,
        after_seq: int,
        upper_bound_seq: int,
        recovery_point_utc: str,
        skew_seconds: int = 60,
        limit: int = 100,
    ) -> tuple[list[dict], int]:
        """Select up to `limit` SYNCED candidates in ascending local_seq order up to upper_bound_seq."""
        rp_dt = datetime.fromisoformat(recovery_point_utc.strip().replace("Z", "+00:00"))
        if rp_dt.tzinfo is None or rp_dt.utcoffset() is None:
            raise ValueError("recovery_point_utc must be timezone-aware")
        cutoff_utc = rp_dt.astimezone(timezone.utc) - timedelta(seconds=skew_seconds)

        candidates: list[dict] = []
        scanned_max_seq = after_seq
        cursor_seq = after_seq

        conn = self._connect()
        try:
            while len(candidates) < limit and cursor_seq < upper_bound_seq:
                rows = conn.execute(
                    """
                    SELECT * FROM attendance_queue
                    WHERE sync_status = 'SYNCED'
                      AND local_seq > ?
                      AND local_seq <= ?
                    ORDER BY local_seq ASC
                    LIMIT 500
                    """,
                    (cursor_seq, upper_bound_seq),
                ).fetchall()
                if not rows:
                    scanned_max_seq = max(scanned_max_seq, upper_bound_seq)
                    break

                for row in rows:
                    seq = int(row["local_seq"])
                    cursor_seq = seq
                    scanned_max_seq = seq
                    raw_ack = row["synced_at_utc"]
                    include = False
                    if not raw_ack or not str(raw_ack).strip():
                        include = True
                    else:
                        try:
                            ack_dt = datetime.fromisoformat(
                                str(raw_ack).strip().replace("Z", "+00:00")
                            )
                            if ack_dt.tzinfo is None or ack_dt.utcoffset() is None:
                                include = True
                            elif ack_dt.astimezone(timezone.utc) >= cutoff_utc:
                                include = True
                        except ValueError:
                            include = True

                    if include:
                        candidates.append(dict(row))
                        if len(candidates) >= limit:
                            break
            return candidates, scanned_max_seq
        finally:
            conn.close()

    def apply_reconciliation_batch_atomically(
        self,
        *,
        recovery_generation: str,
        results: list[dict],
        new_last_checked_seq: int,
        server_ack_at_utc: Optional[str],
        completed: bool,
    ) -> dict:
        """Persist per-event reconciliation outcomes and advance checkpoint in one transaction."""
        normalized_ack: Optional[str] = None
        if server_ack_at_utc is not None:
            parsed = datetime.fromisoformat(
                server_ack_at_utc.strip().replace("Z", "+00:00")
            )
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                normalized_ack = parsed.astimezone(timezone.utc).isoformat()

        now = _utc_now_iso()
        restored_delta = 0
        already_present_delta = 0
        admin_review_delta = 0

        with self._transaction() as conn:
            state_row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            if (
                state_row is None
                or state_row["active_recovery_generation"] != recovery_generation
            ):
                raise RuntimeError(
                    "Active recovery generation changed before reconciliation batch could commit"
                )

            for item in results:
                cid = item["client_event_id"]
                outcome = item["outcome"]
                message = item.get("message")

                if outcome == "CREATED":
                    restored_delta += 1
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET sync_status = 'SYNCED',
                            server_outcome = 'CREATED',
                            sync_outcome = COALESCE(sync_outcome, 'CREATED'),
                            reconcile_outcome = 'CREATED',
                            admin_review_required = 0,
                            synced_at_utc = CASE
                                WHEN synced_at_utc IS NOT NULL AND TRIM(synced_at_utc) != '' THEN synced_at_utc
                                ELSE ?
                            END
                        WHERE client_event_id = ?
                        """,
                        (normalized_ack, cid),
                    )
                elif outcome in ("DUPLICATE_EVENT", "ALREADY_SYNCED"):
                    already_present_delta += 1
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET reconcile_outcome = ?,
                            admin_review_required = 0,
                            synced_at_utc = CASE
                                WHEN synced_at_utc IS NOT NULL AND TRIM(synced_at_utc) != '' THEN synced_at_utc
                                ELSE ?
                            END
                        WHERE client_event_id = ?
                        """,
                        (outcome, normalized_ack, cid),
                    )
                else:
                    admin_review_delta += 1
                    conflict_note = (
                        f"{outcome}: {message}"
                        if isinstance(message, str) and message.strip()
                        else outcome
                    )
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET reconcile_outcome = ?,
                            admin_review_required = 1
                        WHERE client_event_id = ?
                        """,
                        (conflict_note, cid),
                    )

            conn.execute(
                """
                UPDATE reconciliation_state
                SET last_checked_seq = ?,
                    completed = ?,
                    events_checked = events_checked + ?,
                    events_restored = events_restored + ?,
                    events_already_present = events_already_present + ?,
                    events_admin_review = events_admin_review + ?,
                    last_error = NULL,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    new_last_checked_seq,
                    1 if completed else 0,
                    len(results),
                    restored_delta,
                    already_present_delta,
                    admin_review_delta,
                    now,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(updated)

    def record_reconciliation_error(self, error_message: str) -> None:
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE reconciliation_state
                SET last_error = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (error_message, now),
            )

    def update_reconciliation_state(
        self,
        *,
        active_recovery_generation: Optional[str] = None,
        recovery_point_utc: Optional[str] = None,
        replay_window_until_utc: Optional[str] = None,
        last_checked_seq: int = 0,
        upper_bound_seq: Optional[int] = None,
        completed: bool = False,
    ) -> dict:
        if isinstance(last_checked_seq, bool) or not isinstance(last_checked_seq, int) or last_checked_seq < 0:
            raise ValueError("last_checked_seq must be a non-negative integer")
        if upper_bound_seq is not None and (
            isinstance(upper_bound_seq, bool) or not isinstance(upper_bound_seq, int) or upper_bound_seq < 0
        ):
            raise ValueError("upper_bound_seq must be a non-negative integer or None")

        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO reconciliation_state (
                    id,
                    active_recovery_generation,
                    recovery_point_utc,
                    replay_window_until_utc,
                    last_checked_seq,
                    upper_bound_seq,
                    completed,
                    updated_at_utc
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    active_recovery_generation = excluded.active_recovery_generation,
                    recovery_point_utc = excluded.recovery_point_utc,
                    replay_window_until_utc = excluded.replay_window_until_utc,
                    last_checked_seq = excluded.last_checked_seq,
                    upper_bound_seq = excluded.upper_bound_seq,
                    completed = excluded.completed,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    active_recovery_generation,
                    recovery_point_utc,
                    replay_window_until_utc,
                    last_checked_seq,
                    upper_bound_seq,
                    1 if completed else 0,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(row)

    def start_or_resume_reconciliation(
        self,
        *,
        recovery_generation: str,
        recovery_point_utc: str,
        replay_window_until_utc: str,
    ) -> dict:
        """Start a new reconciliation generation (capturing upper_bound_seq once) or resume existing."""
        if not isinstance(recovery_generation, str) or not recovery_generation.strip():
            raise ValueError("recovery_generation must be a non-empty string")
        gen = recovery_generation.strip()
        now = _utc_now_iso()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            if row is not None and row["active_recovery_generation"] == gen:
                return dict(row)

            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(local_seq), 0) AS max_seq FROM attendance_queue"
            ).fetchone()
            upper_bound = int(max_seq_row["max_seq"]) if max_seq_row is not None else 0

            conn.execute(
                """
                INSERT INTO reconciliation_state (
                    id,
                    active_recovery_generation,
                    recovery_point_utc,
                    replay_window_until_utc,
                    last_checked_seq,
                    upper_bound_seq,
                    completed,
                    events_checked,
                    events_restored,
                    events_already_present,
                    events_admin_review,
                    last_error,
                    updated_at_utc
                )
                VALUES (1, ?, ?, ?, 0, ?, 0, 0, 0, 0, 0, NULL, ?)
                ON CONFLICT(id) DO UPDATE SET
                    active_recovery_generation = excluded.active_recovery_generation,
                    recovery_point_utc = excluded.recovery_point_utc,
                    replay_window_until_utc = excluded.replay_window_until_utc,
                    last_checked_seq = 0,
                    upper_bound_seq = excluded.upper_bound_seq,
                    completed = 0,
                    events_checked = 0,
                    events_restored = 0,
                    events_already_present = 0,
                    events_admin_review = 0,
                    last_error = NULL,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (gen, recovery_point_utc, replay_window_until_utc, upper_bound, now),
            )
            updated = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(updated)

    def get_reconciliation_batch(
        self,
        *,
        after_seq: int,
        upper_bound_seq: int,
        recovery_point_utc: str,
        skew_seconds: int = 60,
        limit: int = 100,
    ) -> tuple[list[dict], int]:
        """Select up to `limit` SYNCED candidates in ascending local_seq order up to upper_bound_seq."""
        rp_dt = datetime.fromisoformat(recovery_point_utc.strip().replace("Z", "+00:00"))
        if rp_dt.tzinfo is None or rp_dt.utcoffset() is None:
            raise ValueError("recovery_point_utc must be timezone-aware")
        cutoff_utc = rp_dt.astimezone(timezone.utc) - timedelta(seconds=skew_seconds)

        candidates: list[dict] = []
        scanned_max_seq = after_seq
        cursor_seq = after_seq

        conn = self._connect()
        try:
            while len(candidates) < limit and cursor_seq < upper_bound_seq:
                rows = conn.execute(
                    """
                    SELECT * FROM attendance_queue
                    WHERE sync_status = 'SYNCED'
                      AND local_seq > ?
                      AND local_seq <= ?
                    ORDER BY local_seq ASC
                    LIMIT 500
                    """,
                    (cursor_seq, upper_bound_seq),
                ).fetchall()
                if not rows:
                    scanned_max_seq = max(scanned_max_seq, upper_bound_seq)
                    break

                for row in rows:
                    seq = int(row["local_seq"])
                    cursor_seq = seq
                    scanned_max_seq = seq
                    raw_ack = row["synced_at_utc"]
                    include = False
                    if not raw_ack or not str(raw_ack).strip():
                        include = True
                    else:
                        try:
                            ack_dt = datetime.fromisoformat(
                                str(raw_ack).strip().replace("Z", "+00:00")
                            )
                            if ack_dt.tzinfo is None or ack_dt.utcoffset() is None:
                                include = True
                            elif ack_dt.astimezone(timezone.utc) >= cutoff_utc:
                                include = True
                        except ValueError:
                            include = True

                    if include:
                        candidates.append(dict(row))
                        if len(candidates) >= limit:
                            break
            return candidates, scanned_max_seq
        finally:
            conn.close()

    def apply_reconciliation_batch_atomically(
        self,
        *,
        recovery_generation: str,
        results: list[dict],
        new_last_checked_seq: int,
        server_ack_at_utc: Optional[str],
        completed: bool,
    ) -> dict:
        """Persist per-event reconciliation outcomes and advance checkpoint in one transaction."""
        normalized_ack: Optional[str] = None
        if server_ack_at_utc is not None:
            parsed = datetime.fromisoformat(
                server_ack_at_utc.strip().replace("Z", "+00:00")
            )
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                normalized_ack = parsed.astimezone(timezone.utc).isoformat()

        now = _utc_now_iso()
        restored_delta = 0
        already_present_delta = 0
        admin_review_delta = 0

        with self._transaction() as conn:
            state_row = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            if (
                state_row is None
                or state_row["active_recovery_generation"] != recovery_generation
            ):
                raise RuntimeError(
                    "Active recovery generation changed before reconciliation batch could commit"
                )

            for item in results:
                cid = item["client_event_id"]
                outcome = item["outcome"]
                message = item.get("message")

                if outcome == "CREATED":
                    restored_delta += 1
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET sync_status = 'SYNCED',
                            server_outcome = 'CREATED',
                            sync_outcome = COALESCE(sync_outcome, 'CREATED'),
                            reconcile_outcome = 'CREATED',
                            admin_review_required = 0,
                            synced_at_utc = CASE
                                WHEN synced_at_utc IS NOT NULL AND TRIM(synced_at_utc) != '' THEN synced_at_utc
                                ELSE ?
                            END
                        WHERE client_event_id = ?
                        """,
                        (normalized_ack, cid),
                    )
                elif outcome in ("DUPLICATE_EVENT", "ALREADY_SYNCED"):
                    already_present_delta += 1
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET reconcile_outcome = ?,
                            admin_review_required = 0,
                            synced_at_utc = CASE
                                WHEN synced_at_utc IS NOT NULL AND TRIM(synced_at_utc) != '' THEN synced_at_utc
                                ELSE ?
                            END
                        WHERE client_event_id = ?
                        """,
                        (outcome, normalized_ack, cid),
                    )
                else:
                    admin_review_delta += 1
                    conflict_note = (
                        f"{outcome}: {message}"
                        if isinstance(message, str) and message.strip()
                        else outcome
                    )
                    conn.execute(
                        """
                        UPDATE attendance_queue
                        SET reconcile_outcome = ?,
                            admin_review_required = 1
                        WHERE client_event_id = ?
                        """,
                        (conflict_note, cid),
                    )

            conn.execute(
                """
                UPDATE reconciliation_state
                SET last_checked_seq = ?,
                    completed = ?,
                    events_checked = events_checked + ?,
                    events_restored = events_restored + ?,
                    events_already_present = events_already_present + ?,
                    events_admin_review = events_admin_review + ?,
                    last_error = NULL,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    new_last_checked_seq,
                    1 if completed else 0,
                    len(results),
                    restored_delta,
                    already_present_delta,
                    admin_review_delta,
                    now,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM reconciliation_state WHERE id = 1"
            ).fetchone()
            return dict(updated)

    def record_reconciliation_error(self, error_message: str) -> None:
        now = _utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE reconciliation_state
                SET last_error = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (error_message, now),
            )

    def schedule_attendance_retry(
        self,
        client_event_id: str,
        next_retry_at: str,
        server_outcome: Optional[str] = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE attendance_queue
                SET retry_count = retry_count + 1,
                    next_retry_at = ?,
                    server_outcome = COALESCE(?, server_outcome)
                WHERE client_event_id = ?
                """,
                (next_retry_at, server_outcome, client_event_id),
            )

    # ── Maintenance & Diagnostics ──────────────────────────────────────────────

    def check_integrity(self) -> tuple[bool, str]:
        conn = self._connect()
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            return result == "ok", str(result)
        finally:
            conn.close()

    def get_journal_mode(self) -> str:
        conn = self._connect()
        try:
            return str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        finally:
            conn.close()
