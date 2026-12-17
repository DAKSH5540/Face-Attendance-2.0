import argparse
import fcntl
import hashlib
import hmac
import json
import logging
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol

from app.core.config import (
    ENVIRONMENT,
    RECOVERY_ANCHOR_PATH,
    RECOVERY_MANIFEST_HMAC_KEY,
    RECOVERY_MANIFEST_KEY_ID,
    RECOVERY_MANIFEST_PATH,
    RECOVERY_MANIFEST_VERIFY_KEYS_RAW,
    SECRET_KEY,
)

logger = logging.getLogger(__name__)

RECOVERY_MANIFEST_SCHEMA_VERSION = 1
MIN_PRODUCTION_HMAC_KEY_BYTES = 32


class RecoveryManifestError(ValueError):
    """Raised when an external recovery manifest is malformed, invalid, or tampered."""


class RecoveryRollbackError(RecoveryManifestError):
    """Raised when an update or load detects a rollback or generation conflict."""


class RecoveryAnchorUnavailableError(RuntimeError):
    """Raised when the external recovery sequence anchor cannot be accessed."""


class RecoveryStatus(str, Enum):
    UNCONFIGURED = "unconfigured"
    INACTIVE = "inactive"
    ACTIVE = "active"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RecoveryManifest:
    schema_version: int
    sequence_number: int
    recovery_generation: str
    recovery_point_utc: datetime
    replay_window_until_utc: datetime
    created_at_utc: datetime
    reason: str
    active: bool = True
    key_id: str = "v1"


@dataclass(frozen=True)
class AnchorState:
    highest_sequence: int
    recovery_generation: str
    manifest_digest: Optional[str] = None
    status: str = "committed"


@dataclass(frozen=True)
class RecoveryState:
    status: RecoveryStatus
    manifest: Optional[RecoveryManifest] = None
    rollback_protection: str = "unavailable"
    pending_publication: bool = False
    pending_diagnostic: str = "none"


class RecoverySequenceAnchor(Protocol):
    mode: str  # "unavailable" | "local_dev_only" | "external"

    def read_anchor(self) -> Optional[AnchorState]:
        """Return highest accepted sequence, generation, and digest, or None."""

    def reserve_anchor(
        self,
        *,
        expected_prior_sequence: int,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> AnchorState:
        """Idempotently reserve (sequence_number, recovery_generation, manifest_digest)."""

    def commit_anchor(
        self,
        *,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> None:
        """Mark a matching reservation as committed."""


class UnanchoredSequenceAnchor:
    """Fallback anchor when no external trusted anchor is configured."""

    mode = "unavailable"

    def read_anchor(self) -> Optional[AnchorState]:
        return None

    def reserve_anchor(
        self,
        *,
        expected_prior_sequence: int,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> AnchorState:
        return AnchorState(
            highest_sequence=sequence_number,
            recovery_generation=recovery_generation,
            manifest_digest=manifest_digest,
            status="reserved",
        )

    def commit_anchor(
        self,
        *,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> None:
        return None


def _fsync_directory(dir_path: Path) -> None:
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class LocalFileRecoverySequenceAnchor:
    """
    Development-only single-host sequence anchor.

    LIMITATION: On a single host/filesystem, both the manifest and this local anchor
    could be restored together by a host snapshot. Production deployments must use
    an independent external control-plane anchor (e.g., KMS/SSM/etcd/object-lock store)
    with atomic compare-and-swap (CAS) reservation semantics.
    """

    mode = "local_dev_only"
    _thread_lock = threading.Lock()

    def __init__(self, anchor_path: Path) -> None:
        self.anchor_path = Path(anchor_path)

    def _read_anchor_unlocked(self) -> Optional[AnchorState]:
        if not self.anchor_path.exists():
            return None
        try:
            data = json.loads(self.anchor_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise RecoveryAnchorUnavailableError(
                f"Unable to read recovery anchor: {type(exc).__name__}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise RecoveryManifestError("Malformed recovery anchor") from exc

        seq = data.get("highest_sequence")
        gen = data.get("recovery_generation")
        digest = data.get("manifest_digest")
        status_val = data.get("status", "committed")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            raise RecoveryManifestError("Invalid sequence in recovery anchor")
        if not isinstance(gen, str) or not gen.strip():
            raise RecoveryManifestError("Invalid generation in recovery anchor")
        if digest is not None and (not isinstance(digest, str) or len(digest) != 64):
            raise RecoveryManifestError("Invalid manifest_digest in recovery anchor")
        if status_val not in ("reserved", "committed"):
            raise RecoveryManifestError("Invalid status in recovery anchor")
        return AnchorState(
            highest_sequence=seq,
            recovery_generation=gen.strip(),
            manifest_digest=digest,
            status=status_val,
        )

    def _write_anchor_unlocked(self, state: AnchorState) -> None:
        self.anchor_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "highest_sequence": int(state.highest_sequence),
            "recovery_generation": state.recovery_generation,
            "manifest_digest": state.manifest_digest,
            "status": state.status,
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.anchor_path.name}.",
            dir=str(self.anchor_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                tmp_f.write(json.dumps(payload, sort_keys=True) + "\n")
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.anchor_path)
            os.chmod(self.anchor_path, 0o600)
            _fsync_directory(self.anchor_path.parent)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def read_anchor(self) -> Optional[AnchorState]:
        return self._read_anchor_unlocked()

    def reserve_anchor(
        self,
        *,
        expected_prior_sequence: int,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> AnchorState:
        self.anchor_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.anchor_path.with_suffix(self.anchor_path.suffix + ".lock")
        with self._thread_lock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    current = self._read_anchor_unlocked()
                    if current is not None:
                        # Idempotent retry of the exact same reservation
                        if (
                            current.highest_sequence == sequence_number
                            and current.recovery_generation == recovery_generation
                        ):
                            if current.manifest_digest == manifest_digest:
                                return current
                            raise RecoveryRollbackError(
                                "Reservation conflict: different manifest_digest for existing sequence and generation"
                            )
                        if sequence_number < current.highest_sequence:
                            raise RecoveryRollbackError(
                                f"Refusing rollback from anchor sequence {current.highest_sequence} to {sequence_number}"
                            )
                        if sequence_number == current.highest_sequence:
                            raise RecoveryRollbackError(
                                "Concurrent reservation conflict at same sequence number"
                            )
                        if recovery_generation == current.recovery_generation:
                            raise RecoveryRollbackError(
                                "Refusing to reuse anchor recovery_generation with a different sequence"
                            )
                        if current.highest_sequence != expected_prior_sequence:
                            raise RecoveryRollbackError(
                                f"Concurrent reservation conflict: expected prior sequence {expected_prior_sequence}, found {current.highest_sequence}"
                            )
                    elif expected_prior_sequence != 0:
                        raise RecoveryRollbackError(
                            f"Concurrent reservation conflict: expected prior sequence {expected_prior_sequence}, found 0"
                        )

                    reserved = AnchorState(
                        highest_sequence=sequence_number,
                        recovery_generation=recovery_generation,
                        manifest_digest=manifest_digest,
                        status="reserved",
                    )
                    self._write_anchor_unlocked(reserved)
                    return reserved
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def commit_anchor(
        self,
        *,
        sequence_number: int,
        recovery_generation: str,
        manifest_digest: str,
    ) -> None:
        lock_path = self.anchor_path.with_suffix(self.anchor_path.suffix + ".lock")
        with self._thread_lock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    current = self._read_anchor_unlocked()
                    if (
                        current is None
                        or current.highest_sequence != sequence_number
                        or current.recovery_generation != recovery_generation
                        or current.manifest_digest != manifest_digest
                    ):
                        raise RecoveryRollbackError(
                            "Cannot commit anchor: reservation state does not match"
                        )
                    if current.status == "committed":
                        return
                    self._write_anchor_unlocked(
                        AnchorState(
                            highest_sequence=sequence_number,
                            recovery_generation=recovery_generation,
                            manifest_digest=manifest_digest,
                            status="committed",
                        )
                    )
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def parse_verify_keys(raw: str) -> dict[str, bytes]:
    """Parse RECOVERY_MANIFEST_VERIFY_KEYS strictly; reject malformed entries."""
    if not raw or not raw.strip():
        return {}
    cleaned = raw.strip()
    if cleaned.startswith("{"):
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise RecoveryManifestError(
                "Malformed JSON in RECOVERY_MANIFEST_VERIFY_KEYS"
            ) from exc
        if not isinstance(parsed, dict):
            raise RecoveryManifestError(
                "RECOVERY_MANIFEST_VERIFY_KEYS JSON must be an object"
            )
        result: dict[str, bytes] = {}
        for k, v in parsed.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v:
                raise RecoveryManifestError(
                    "Invalid key/value entry in RECOVERY_MANIFEST_VERIFY_KEYS"
                )
            result[k.strip()] = v.encode("utf-8")
        return result

    result = {}
    for pair in cleaned.split(","):
        item = pair.strip()
        if not item:
            raise RecoveryManifestError(
                "Empty entry in RECOVERY_MANIFEST_VERIFY_KEYS"
            )
        if "=" not in item:
            raise RecoveryManifestError(
                "Malformed entry in RECOVERY_MANIFEST_VERIFY_KEYS (expected kid=secret)"
            )
        kid, val = item.split("=", 1)
        if not kid.strip() or not val:
            raise RecoveryManifestError(
                "Empty key ID or secret in RECOVERY_MANIFEST_VERIFY_KEYS"
            )
        result[kid.strip()] = val.encode("utf-8")
    return result


class RecoveryKeyRing:
    """Manages independent HMAC signing and verification keys keyed by `kid`."""

    def __init__(
        self,
        *,
        active_kid: str = RECOVERY_MANIFEST_KEY_ID,
        active_key: Optional[str] = RECOVERY_MANIFEST_HMAC_KEY,
        verify_keys: Optional[Mapping[str, bytes]] = None,
        verify_keys_raw: Optional[str] = None,
        environment: str = ENVIRONMENT,
    ) -> None:
        self.active_kid = active_kid.strip() or "v1"
        keys: dict[str, bytes] = {}
        if verify_keys is not None:
            keys.update({str(k): bytes(v) for k, v in verify_keys.items()})
        else:
            raw_to_parse = (
                verify_keys_raw
                if verify_keys_raw is not None
                else RECOVERY_MANIFEST_VERIFY_KEYS_RAW
            )
            if raw_to_parse:
                keys.update(parse_verify_keys(raw_to_parse))

        if active_key and active_key.strip():
            key_bytes = active_key.strip().encode("utf-8")
            if environment == "production" and len(key_bytes) < MIN_PRODUCTION_HMAC_KEY_BYTES:
                raise RecoveryManifestError(
                    f"RECOVERY_MANIFEST_HMAC_KEY must be at least {MIN_PRODUCTION_HMAC_KEY_BYTES} bytes in production."
                )
            self._active_key = key_bytes
            keys[self.active_kid] = self._active_key
        else:
            if environment == "production":
                raise RecoveryManifestError(
                    "RECOVERY_MANIFEST_HMAC_KEY is required in production."
                )
            # Explicit development-only fallback; never available in production.
            self._active_key = hmac.new(
                SECRET_KEY.encode("utf-8"),
                b"face-attendance-dev-only-recovery-manifest-v1",
                hashlib.sha256,
            ).digest()
            keys.setdefault(self.active_kid, self._active_key)

        self._verify_keys = keys

    def sign(self, payload: dict[str, Any]) -> dict[str, str]:
        sig = hmac.new(self._active_key, _canonical_body(payload), hashlib.sha256).hexdigest()
        return {"algorithm": "hmac-sha256", "kid": self.active_kid, "signature": sig}

    def verify(self, payload: dict[str, Any], integrity: Any) -> str:
        if not isinstance(integrity, dict):
            raise RecoveryManifestError("Missing integrity metadata")
        if integrity.get("algorithm") != "hmac-sha256":
            raise RecoveryManifestError("Unsupported integrity algorithm")
        kid = integrity.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise RecoveryManifestError("Missing integrity key ID (kid)")
        kid = kid.strip()
        key = self._verify_keys.get(kid)
        if key is None:
            raise RecoveryManifestError(f"Unknown recovery manifest key ID: {kid!r}")
        sig = integrity.get("signature")
        if not isinstance(sig, str) or not sig.strip():
            raise RecoveryManifestError("Missing integrity signature")
        expected = hmac.new(key, _canonical_body(payload), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig.strip().lower(), expected):
            raise RecoveryManifestError("Recovery manifest integrity verification failed")
        return kid


def _canonical_body(payload: dict[str, Any]) -> bytes:
    body = {k: v for k, v in payload.items() if k != "integrity"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _parse_utc_iso(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise RecoveryManifestError(f"Missing or invalid timestamp '{field_name}'")
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise RecoveryManifestError(f"Invalid ISO timestamp '{field_name}'") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise RecoveryManifestError(f"Timestamp '{field_name}' must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _validate_manifest_dict(data: Any, keyring: RecoveryKeyRing) -> RecoveryManifest:
    if not isinstance(data, dict):
        raise RecoveryManifestError("Recovery manifest must be a JSON object")

    version = data.get("schema_version")
    if isinstance(version, bool) or version != RECOVERY_MANIFEST_SCHEMA_VERSION:
        raise RecoveryManifestError(f"Unsupported schema_version: {version!r}")

    seq = data.get("sequence_number")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise RecoveryManifestError("sequence_number must be a positive integer")

    gen_raw = data.get("recovery_generation")
    if not isinstance(gen_raw, str) or not gen_raw.strip():
        raise RecoveryManifestError("recovery_generation must be a non-empty UUID")
    try:
        parsed_uuid = uuid.UUID(gen_raw.strip())
    except ValueError as exc:
        raise RecoveryManifestError("recovery_generation must be a valid UUID") from exc

    recovery_point = _parse_utc_iso(data.get("recovery_point_utc"), "recovery_point_utc")
    replay_until = _parse_utc_iso(
        data.get("replay_window_until_utc"), "replay_window_until_utc"
    )
    created_at = _parse_utc_iso(data.get("created_at_utc"), "created_at_utc")

    if replay_until < recovery_point:
        raise RecoveryManifestError(
            "replay_window_until_utc cannot be earlier than recovery_point_utc"
        )

    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
        raise RecoveryManifestError("reason must be a non-empty string (<= 500 chars)")

    active = data.get("active", True)
    if not isinstance(active, bool):
        raise RecoveryManifestError("active must be a boolean")

    kid = keyring.verify(data, data.get("integrity"))

    return RecoveryManifest(
        schema_version=version,
        sequence_number=seq,
        recovery_generation=str(parsed_uuid),
        recovery_point_utc=recovery_point,
        replay_window_until_utc=replay_until,
        created_at_utc=created_at,
        reason=reason.strip(),
        active=active,
        key_id=kid,
    )


class FileRecoveryManifestStore:
    """Anchor-first, atomic, HMAC-verified external recovery manifest store (local POSIX only)."""

    _thread_lock = threading.Lock()

    def __init__(
        self,
        manifest_path: Optional[Path],
        *,
        hmac_key: Optional[str] = None,
        key_id: str = RECOVERY_MANIFEST_KEY_ID,
        verify_keys: Optional[Mapping[str, bytes]] = None,
        keyring: Optional[RecoveryKeyRing] = None,
        anchor: Optional[RecoverySequenceAnchor] = None,
        environment: str = ENVIRONMENT,
    ) -> None:
        self.manifest_path = Path(manifest_path) if manifest_path is not None else None
        self._keyring = keyring or (
            RecoveryKeyRing(
                active_kid=key_id,
                active_key=hmac_key if hmac_key is not None else RECOVERY_MANIFEST_HMAC_KEY,
                verify_keys=verify_keys,
                environment=environment,
            )
            if (self.manifest_path is not None or hmac_key is not None or verify_keys is not None)
            else None
        )
        self._anchor: RecoverySequenceAnchor = anchor or UnanchoredSequenceAnchor()

    @property
    def pending_path(self) -> Optional[Path]:
        if self.manifest_path is None:
            return None
        return Path(f"{self.manifest_path}.pending")

    def _compute_pending_diagnostic(
        self, anchor_state: Optional[AnchorState]
    ) -> str:
        p_path = self.pending_path
        has_pending = p_path is not None and p_path.exists()
        if not has_pending:
            if anchor_state is not None and anchor_state.status == "reserved":
                return "reservation_without_pending"
            return "none"

        # Pending file exists; check alignment without leaking bytes
        pending_digest = None
        pending_seq = None
        pending_gen = None
        try:
            p_bytes = p_path.read_bytes()
            pending_digest = hashlib.sha256(p_bytes).hexdigest()
            p_data = json.loads(p_bytes.decode("utf-8"))
            if isinstance(p_data, dict):
                pending_seq = p_data.get("sequence_number")
                pending_gen = p_data.get("recovery_generation")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

        if anchor_state is None:
            return "pending_without_reservation"

        matches_anchor = (
            pending_seq == anchor_state.highest_sequence
            and pending_gen == anchor_state.recovery_generation
            and (
                anchor_state.manifest_digest is None
                or pending_digest == anchor_state.manifest_digest
            )
        )
        if anchor_state.status == "reserved":
            return (
                "reserved_with_pending"
                if matches_anchor
                else "pending_without_reservation"
            )
        if anchor_state.status == "committed" and matches_anchor:
            return "committed_with_stale_pending"
        return "pending_without_reservation"

    def _load_bytes_and_manifest(self) -> tuple[Optional[bytes], Optional[RecoveryManifest]]:
        if self.manifest_path is None or not self.manifest_path.exists():
            return None, None
        if self._keyring is None:
            raise RecoveryManifestError("Recovery keyring is not initialized")
        raw_bytes = self.manifest_path.read_bytes()
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RecoveryManifestError(f"Unable to parse recovery manifest: {exc}") from exc
        return raw_bytes, _validate_manifest_dict(data, self._keyring)

    def load(self) -> Optional[RecoveryManifest]:
        _, manifest = self._load_bytes_and_manifest()
        return manifest

    def evaluate(self, *, now_utc: Optional[datetime] = None) -> RecoveryState:
        """Evaluate explicit recovery state, verifying integrity, anchor sequence, and digest."""
        if self.manifest_path is None:
            return RecoveryState(
                status=RecoveryStatus.UNCONFIGURED,
                manifest=None,
                rollback_protection=self._anchor.mode,
            )

        try:
            anchor_state = self._anchor.read_anchor()
        except RecoveryAnchorUnavailableError as exc:
            logger.warning("Recovery sequence anchor unavailable (%s)", type(exc).__name__)
            return RecoveryState(
                status=RecoveryStatus.UNAVAILABLE,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_diagnostic="anchor_unavailable",
            )
        except RecoveryManifestError as exc:
            logger.warning("Recovery sequence anchor invalid (%s)", type(exc).__name__)
            return RecoveryState(
                status=RecoveryStatus.INVALID,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_diagnostic="anchor_invalid",
            )

        pending_diag = self._compute_pending_diagnostic(anchor_state)

        if anchor_state is not None and anchor_state.status != "committed":
            logger.warning(
                "Recovery anchor is RESERVED (not committed); refusing ACTIVE state (diag=%s)",
                pending_diag,
            )
            return RecoveryState(
                status=RecoveryStatus.INVALID,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_publication=True,
                pending_diagnostic=pending_diag,
            )

        if not self.manifest_path.exists():
            return RecoveryState(
                status=RecoveryStatus.INVALID,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_publication=False,
                pending_diagnostic=pending_diag,
            )

        try:
            raw_bytes, manifest = self._load_bytes_and_manifest()
        except (PermissionError, OSError) as exc:
            logger.warning("Recovery manifest temporarily unavailable (%s)", type(exc).__name__)
            return RecoveryState(
                status=RecoveryStatus.UNAVAILABLE,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_diagnostic=pending_diag,
            )
        except RecoveryManifestError as exc:
            logger.warning("Recovery manifest invalid (%s)", type(exc).__name__)
            return RecoveryState(
                status=RecoveryStatus.INVALID,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_diagnostic=pending_diag,
            )

        if manifest is None or raw_bytes is None:
            return RecoveryState(
                status=RecoveryStatus.INVALID,
                manifest=None,
                rollback_protection=self._anchor.mode,
                pending_diagnostic=pending_diag,
            )

        if anchor_state is not None:
            if manifest.sequence_number < anchor_state.highest_sequence:
                logger.warning("Recovery manifest behind committed anchor")
                return RecoveryState(
                    status=RecoveryStatus.INVALID,
                    manifest=None,
                    rollback_protection=self._anchor.mode,
                    pending_publication=False,
                    pending_diagnostic=pending_diag,
                )
            if manifest.sequence_number > anchor_state.highest_sequence:
                logger.warning("Recovery manifest sequence exceeds trusted anchor")
                return RecoveryState(
                    status=RecoveryStatus.INVALID,
                    manifest=None,
                    rollback_protection=self._anchor.mode,
                    pending_diagnostic=pending_diag,
                )
            if manifest.recovery_generation != anchor_state.recovery_generation:
                logger.warning("Recovery manifest generation mismatch against anchor")
                return RecoveryState(
                    status=RecoveryStatus.INVALID,
                    manifest=None,
                    rollback_protection=self._anchor.mode,
                    pending_diagnostic=pending_diag,
                )
            if anchor_state.manifest_digest is not None:
                actual_digest = hashlib.sha256(raw_bytes).hexdigest()
                if not hmac.compare_digest(actual_digest, anchor_state.manifest_digest):
                    logger.warning("Recovery manifest digest mismatch against anchor")
                    return RecoveryState(
                        status=RecoveryStatus.INVALID,
                        manifest=None,
                        rollback_protection=self._anchor.mode,
                        pending_diagnostic=pending_diag,
                    )

        ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if not manifest.active or manifest.replay_window_until_utc <= ref_now:
            return RecoveryState(
                status=RecoveryStatus.INACTIVE,
                manifest=manifest,
                rollback_protection=self._anchor.mode,
                pending_diagnostic=pending_diag,
            )

        return RecoveryState(
            status=RecoveryStatus.ACTIVE,
            manifest=manifest,
            rollback_protection=self._anchor.mode,
            pending_diagnostic=pending_diag,
        )

    def _write_bytes_atomically(self, target_path: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_path.name}.",
            dir=str(target_path.parent),
        )
        try:
            with os.fdopen(fd, "wb") as tmp_f:
                tmp_f.write(data)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target_path)
            os.chmod(target_path, 0o600)
            _fsync_directory(target_path.parent)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def _write_manifest_bytes_atomically(self, signed_bytes: bytes) -> None:
        assert self.manifest_path is not None
        self._write_bytes_atomically(self.manifest_path, signed_bytes)

    def publish_signed_bytes(
        self,
        signed_bytes: bytes,
        *,
        create_parent_dir: bool = False,
    ) -> RecoveryManifest:
        """Anchor-first atomic publication of an already-signed canonical manifest."""
        if self.manifest_path is None:
            raise RecoveryManifestError("RECOVERY_MANIFEST_PATH is not configured")
        if self._keyring is None:
            self._keyring = RecoveryKeyRing()

        try:
            data = json.loads(signed_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RecoveryManifestError(f"Invalid signed manifest bytes: {exc}") from exc
        manifest = _validate_manifest_dict(data, self._keyring)
        manifest_digest = hashlib.sha256(signed_bytes).hexdigest()

        if create_parent_dir:
            self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.manifest_path.parent.is_dir():
            raise RecoveryManifestError("Recovery manifest parent directory does not exist")
        try:
            os.chmod(self.manifest_path.parent, 0o700)
        except OSError:
            pass

        lock_path = self.manifest_path.with_suffix(self.manifest_path.suffix + ".lock")
        with self._thread_lock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                try:
                    os.chmod(lock_path, 0o600)
                except OSError:
                    pass
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    return self._publish_signed_bytes_locked(signed_bytes)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _finalize_pending_locked(self, pending_bytes: bytes) -> RecoveryManifest:
        assert self.manifest_path is not None
        p_path = self.pending_path
        assert p_path is not None
        if self._keyring is None:
            self._keyring = RecoveryKeyRing()

        try:
            data = json.loads(pending_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RecoveryManifestError(f"Invalid pending manifest bytes: {exc}") from exc
        manifest = _validate_manifest_dict(data, self._keyring)
        manifest_digest = hashlib.sha256(pending_bytes).hexdigest()

        existing = self.load()
        anchor_state = self._anchor.read_anchor()

        # Interrupted cleanup case: anchor already committed and matches pending + on-disk manifest
        if (
            anchor_state is not None
            and anchor_state.status == "committed"
            and anchor_state.highest_sequence == manifest.sequence_number
            and anchor_state.recovery_generation == manifest.recovery_generation
            and anchor_state.manifest_digest == manifest_digest
        ):
            disk_bytes, verified = self._load_bytes_and_manifest()
            if (
                disk_bytes is not None
                and verified is not None
                and hashlib.sha256(disk_bytes).hexdigest() == manifest_digest
            ):
                if p_path.exists():
                    p_path.unlink()
                    _fsync_directory(self.manifest_path.parent)
                return verified

        expected_prior = anchor_state.highest_sequence if anchor_state else 0
        if existing is not None and anchor_state is None:
            if manifest.sequence_number <= existing.sequence_number:
                raise RecoveryRollbackError(
                    f"Refusing rollback from sequence {existing.sequence_number} to {manifest.sequence_number}"
                )
            if manifest.recovery_generation == existing.recovery_generation:
                raise RecoveryRollbackError(
                    "Refusing to reuse existing recovery_generation"
                )

        # Step 7: Reserve in trusted anchor
        self._anchor.reserve_anchor(
            expected_prior_sequence=expected_prior,
            sequence_number=manifest.sequence_number,
            recovery_generation=manifest.recovery_generation,
            manifest_digest=manifest_digest,
        )

        # Step 8-9: Atomically publish the exact staged bytes + directory fsync
        self._write_manifest_bytes_atomically(pending_bytes)

        # Step 10: Verify published manifest on disk against anchor
        disk_bytes, verified = self._load_bytes_and_manifest()
        if (
            disk_bytes is None
            or verified is None
            or hashlib.sha256(disk_bytes).hexdigest() != manifest_digest
        ):
            raise RecoveryManifestError(
                "Published manifest failed post-write anchor verification"
            )

        # Step 11: Commit anchor reservation
        self._anchor.commit_anchor(
            sequence_number=verified.sequence_number,
            recovery_generation=verified.recovery_generation,
            manifest_digest=manifest_digest,
        )

        # Step 12: Verify committed state
        post_anchor = self._anchor.read_anchor()
        if self._anchor.mode != "unavailable":
            if (
                post_anchor is None
                or post_anchor.status != "committed"
                or post_anchor.manifest_digest != manifest_digest
            ):
                raise RecoveryManifestError(
                    "Anchor failed post-commit verification"
                )

        # Step 13: Remove .pending and fsync parent directory
        if p_path.exists():
            p_path.unlink()
            _fsync_directory(self.manifest_path.parent)
        return verified

    def _publish_signed_bytes_locked(self, signed_bytes: bytes) -> RecoveryManifest:
        p_path = self.pending_path
        assert p_path is not None
        if not p_path.exists():
            self._write_bytes_atomically(p_path, signed_bytes)
        else:
            existing_pending = p_path.read_bytes()
            if existing_pending != signed_bytes:
                raise RecoveryRollbackError(
                    "Conflicting .pending file already exists; use --resume or inspect before aborting"
                )
        return self._finalize_pending_locked(signed_bytes)

    def resume(self) -> RecoveryManifest:
        """Resume an interrupted publication from <manifest_path>.pending without re-signing."""
        if self.manifest_path is None or self.pending_path is None:
            raise RecoveryManifestError("RECOVERY_MANIFEST_PATH is not configured")
        if not self.manifest_path.parent.is_dir():
            raise RecoveryManifestError("Recovery manifest parent directory does not exist")

        lock_path = self.manifest_path.with_suffix(self.manifest_path.suffix + ".lock")
        with self._thread_lock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                try:
                    os.chmod(lock_path, 0o600)
                except OSError:
                    pass
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    if not self.pending_path.exists():
                        raise RecoveryManifestError(
                            "No .pending recovery publication file found to resume"
                        )
                    pending_bytes = self.pending_path.read_bytes()
                    return self._finalize_pending_locked(pending_bytes)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def build_signed_bytes(
        self,
        *,
        recovery_point_utc: datetime,
        replay_window_until_utc: datetime,
        reason: str,
        recovery_generation: Optional[str] = None,
        sequence_number: Optional[int] = None,
        active: bool = True,
    ) -> bytes:
        """Construct and sign canonical manifest bytes for anchor-first publication/retry."""
        if self._keyring is None:
            self._keyring = RecoveryKeyRing()
        if recovery_point_utc.tzinfo is None or replay_window_until_utc.tzinfo is None:
            raise RecoveryManifestError("Timestamps must be timezone-aware")

        rp_utc = recovery_point_utc.astimezone(timezone.utc)
        rw_utc = replay_window_until_utc.astimezone(timezone.utc)
        if rw_utc < rp_utc:
            raise RecoveryManifestError(
                "replay_window_until_utc cannot be earlier than recovery_point_utc"
            )
        cleaned_reason = reason.strip()
        if not cleaned_reason or len(cleaned_reason) > 500:
            raise RecoveryManifestError("reason must be a non-empty string (<= 500 chars)")

        gen = str(uuid.UUID(recovery_generation)) if recovery_generation else str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc)

        if sequence_number is None:
            existing = self.load()
            anchor_state = self._anchor.read_anchor()
            min_seq = 0
            if existing is not None:
                min_seq = max(min_seq, existing.sequence_number)
            if anchor_state is not None:
                min_seq = max(min_seq, anchor_state.highest_sequence)
            next_seq = min_seq + 1
        else:
            next_seq = sequence_number

        payload: dict[str, Any] = {
            "schema_version": RECOVERY_MANIFEST_SCHEMA_VERSION,
            "sequence_number": next_seq,
            "recovery_generation": gen,
            "recovery_point_utc": rp_utc.isoformat(),
            "replay_window_until_utc": rw_utc.isoformat(),
            "created_at_utc": now_utc.isoformat(),
            "reason": cleaned_reason,
            "active": bool(active),
        }
        payload["integrity"] = self._keyring.sign(payload)
        return (json.dumps(payload, indent=2) + "\n").encode("utf-8")

    def publish(
        self,
        *,
        recovery_point_utc: datetime,
        replay_window_until_utc: datetime,
        reason: str,
        recovery_generation: Optional[str] = None,
        sequence_number: Optional[int] = None,
        active: bool = True,
        create_parent_dir: bool = False,
    ) -> RecoveryManifest:
        if self.manifest_path is None:
            raise RecoveryManifestError("RECOVERY_MANIFEST_PATH is not configured")
        if create_parent_dir:
            self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.manifest_path.parent.is_dir():
            raise RecoveryManifestError("Recovery manifest parent directory does not exist")

        if sequence_number is None:
            # Serialize check + .pending creation + reservation + commit under one lock
            lock_path = self.manifest_path.with_suffix(self.manifest_path.suffix + ".lock")
            with self._thread_lock:
                with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                    try:
                        if self.pending_path is not None and self.pending_path.exists():
                            raise RecoveryManifestError(
                                "Pending recovery publication already exists; run --resume"
                            )
                        anchor_state = self._anchor.read_anchor()
                        if anchor_state is not None and anchor_state.status == "reserved":
                            raise RecoveryManifestError(
                                "Existing anchor reservation is pending; run --resume"
                            )
                        signed_bytes = self.build_signed_bytes(
                            recovery_point_utc=recovery_point_utc,
                            replay_window_until_utc=replay_window_until_utc,
                            reason=reason,
                            recovery_generation=recovery_generation,
                            sequence_number=None,
                            active=active,
                        )
                        return self._publish_signed_bytes_locked(signed_bytes)
                    finally:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        signed_bytes = self.build_signed_bytes(
            recovery_point_utc=recovery_point_utc,
            replay_window_until_utc=replay_window_until_utc,
            reason=reason,
            recovery_generation=recovery_generation,
            sequence_number=sequence_number,
            active=active,
        )
        return self.publish_signed_bytes(
            signed_bytes, create_parent_dir=create_parent_dir
        )


def get_default_manifest_store() -> FileRecoveryManifestStore:
    path = Path(RECOVERY_MANIFEST_PATH) if RECOVERY_MANIFEST_PATH else None
    anchor: RecoverySequenceAnchor = (
        LocalFileRecoverySequenceAnchor(Path(RECOVERY_ANCHOR_PATH))
        if RECOVERY_ANCHOR_PATH
        else UnanchoredSequenceAnchor()
    )
    return FileRecoveryManifestStore(path, anchor=anchor)


def evaluate_recovery_state(
    store: Optional[FileRecoveryManifestStore] = None,
) -> RecoveryState:
    """Evaluate typed recovery state safely without exposing secrets or raising on I/O errors."""
    try:
        target = store or get_default_manifest_store()
        return target.evaluate()
    except Exception as exc:
        logger.warning("Recovery state evaluation failed (%s)", type(exc).__name__)
        return RecoveryState(
            status=RecoveryStatus.INVALID,
            manifest=None,
            rollback_protection="unavailable",
        )


def get_recovery_metadata_safe(
    store: Optional[FileRecoveryManifestStore] = None,
) -> Optional[RecoveryManifest]:
    """Return active RecoveryManifest if ACTIVE, otherwise None."""
    state = evaluate_recovery_state(store)
    if state.status == RecoveryStatus.ACTIVE:
        return state.manifest
    return None


def _cli() -> int:
    parser = argparse.ArgumentParser(
        description="Operator utility to publish or resume an external PITR recovery manifest."
    )
    parser.add_argument("--manifest-path", required=True)
    parser.add_argument("--anchor-path", default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--recovery-point-utc", default=None)
    parser.add_argument("--replay-window-hours", type=int, default=168)
    parser.add_argument("--reason", default=None)
    parser.add_argument("--sequence-number", type=int, default=None)
    parser.add_argument("--generation", default=None)
    parser.add_argument("--inactive", action="store_true")
    parser.add_argument("--create-dir", action="store_true")
    args = parser.parse_args()

    anchor: RecoverySequenceAnchor = (
        LocalFileRecoverySequenceAnchor(Path(args.anchor_path))
        if args.anchor_path
        else UnanchoredSequenceAnchor()
    )
    store = FileRecoveryManifestStore(Path(args.manifest_path), anchor=anchor)

    if args.status:
        st = store.evaluate()
        print(
            f"status={st.status.value} rollback_protection={st.rollback_protection} "
            f"pending_publication={st.pending_publication} pending_diagnostic={st.pending_diagnostic}"
        )
        return 0

    if args.resume:
        manifest = store.resume()
        print(
            f"Resumed recovery manifest: seq={manifest.sequence_number} "
            f"kid={manifest.key_id} active={manifest.active} "
            f"generation={manifest.recovery_generation}"
        )
        return 0

    if not args.recovery_point_utc or not args.reason:
        parser.error("--recovery-point-utc and --reason are required unless --resume or --status is set")

    rp = _parse_utc_iso(args.recovery_point_utc, "recovery_point_utc")
    rw = datetime.now(timezone.utc) + timedelta(hours=args.replay_window_hours)
    manifest = store.publish(
        recovery_point_utc=rp,
        replay_window_until_utc=rw,
        reason=args.reason,
        recovery_generation=args.generation,
        sequence_number=args.sequence_number,
        active=not args.inactive,
        create_parent_dir=args.create_dir,
    )
    print(
        f"Published recovery manifest: seq={manifest.sequence_number} "
        f"kid={manifest.key_id} active={manifest.active} "
        f"generation={manifest.recovery_generation}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
