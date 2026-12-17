import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8000/api/v1"
SERVER_CONFIG_FILENAME = "server_config.json"
_DEV_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1"})


def validate_server_url(raw_url: str, *, require_https: bool = False) -> str:
    """Validate and normalize an API URL; require HTTPS except for localhost/127.0.0.1."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("Server URL must not be empty.")

    cleaned = raw_url.strip()
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Server URL must use HTTP or HTTPS.")

    if not parsed.netloc or not parsed.hostname:
        raise ValueError("Server URL must include a valid host.")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Server URL must not include embedded credentials.")

    if parsed.query or parsed.fragment:
        raise ValueError("Server URL must not include query parameters or fragments.")

    hostname = parsed.hostname.lower()
    if scheme == "http" and (require_https or hostname not in _DEV_HTTP_HOSTS):
        raise ValueError(
            "Production server URLs must use HTTPS (HTTP is only allowed for localhost or 127.0.0.1)."
        )

    normalized_path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, normalized_path, "", ""))


def _restrict_permissions(path: Path, *, is_dir: bool = False) -> None:
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError:
            pass


def get_server_config_path(app_data_dir: Optional[Path] = None) -> Path:
    """Return the path to server_config.json inside the app data directory."""
    if app_data_dir is None:
        from services.local_db import get_default_app_data_dir

        base_dir = get_default_app_data_dir()
    else:
        base_dir = Path(app_data_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        _restrict_permissions(base_dir, is_dir=True)
    return base_dir / SERVER_CONFIG_FILENAME


def load_saved_server_url(config_path: Optional[Path] = None) -> Optional[str]:
    """Load and validate the persisted server URL if present, otherwise return None."""
    target: Optional[Path] = None
    try:
        target = Path(config_path) if config_path is not None else get_server_config_path()
        if not target.exists():
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        raw = data.get("api_base_url")
        if not isinstance(raw, str) or not raw.strip():
            return None
        return validate_server_url(raw)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring invalid or inaccessible saved server config (%s): %s", target or "default", exc)
        return None


def save_server_url(
    raw_url: str,
    *,
    config_path: Optional[Path] = None,
    require_https: bool = False,
) -> str:
    """Validate and atomically persist the server URL without storing any secrets."""
    normalized = validate_server_url(raw_url, require_https=require_https)
    target = Path(config_path) if config_path is not None else get_server_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(target.parent, is_dir=True)

    payload = json.dumps({"api_base_url": normalized}, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".server_config_", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        _restrict_permissions(tmp_path, is_dir=False)
        os.replace(tmp_path, target)
        _restrict_permissions(target, is_dir=False)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return normalized


def resolve_base_url(*, config_path: Optional[Path] = None) -> str:
    """Resolve API base URL: FACE_ATTENDANCE_API_URL env > saved JSON > localhost default."""
    env_url = os.getenv("FACE_ATTENDANCE_API_URL")
    if env_url is not None and env_url.strip():
        return validate_server_url(env_url)

    saved = load_saved_server_url(config_path=config_path)
    if saved is not None:
        return saved

    return DEFAULT_BASE_URL


BASE_URL = resolve_base_url()
PERIODIC_SYNC_INTERVAL_MS = 5 * 60 * 1000  # 5 minutes

# Offline authorization and cache freshness policy (seconds)
OFFLINE_AUTH_MAX_AGE_SECONDS = 86400
EMBEDDING_CACHE_MAX_AGE_SECONDS = 86400
METADATA_CACHE_MAX_AGE_SECONDS = 86400
CLOCK_SKEW_TOLERANCE_SECONDS = 60
