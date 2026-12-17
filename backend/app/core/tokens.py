import hashlib
import hmac
import secrets
from typing import Optional


def generate_secure_token() -> tuple[str, str]:
    """Generate a cryptographically random URL-safe token and its SHA-256 hex digest."""
    raw_token = secrets.token_urlsafe(32)
    return raw_token, hash_token(raw_token)


def hash_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of a raw verification, invitation, or device token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_token_hash(raw_token: str, stored_hash: Optional[str]) -> bool:
    """Verify a raw token against a stored SHA-256 hex digest in constant time."""
    if not raw_token or not stored_hash:
        return False
    return hmac.compare_digest(hash_token(raw_token), stored_hash)
