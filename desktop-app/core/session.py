from typing import Optional


class Session:
    """In-memory human-user session for desktop API clients."""

    token: Optional[str] = None
    user: Optional[dict] = None

    @classmethod
    def set(cls, token: str, user: Optional[dict] = None) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Human access token must be a non-empty string")
        cls.token = token
        cls.user = dict(user) if user is not None else None

    @classmethod
    def clear(cls) -> None:
        cls.token = None
        cls.user = None

    @classmethod
    def is_authenticated(cls) -> bool:
        return cls.token is not None
