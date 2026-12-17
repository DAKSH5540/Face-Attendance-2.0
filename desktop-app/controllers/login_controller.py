import logging
from typing import Any, Optional

from api.auth_api import AuthAPI, AuthenticationError, AuthForbiddenError
from core.session import Session

logger = logging.getLogger(__name__)


class LoginController:
    """Handles human-user login, multi-institute selection, and Session lifecycle."""

    def __init__(
        self,
        *,
        auth_api: Optional[AuthAPI] = None,
        session_cls: type[Session] = Session,
    ) -> None:
        self._auth_api = auth_api or AuthAPI()
        self._session = session_cls

    @staticmethod
    def login(email: str, password: str) -> tuple[bool, Any]:
        if not email:
            return False, "Email is required"
        if not password:
            return False, "Password is required"
        response = AuthAPI.login(email, password)
        if response.status_code == 200:
            return True, response.json()
        try:
            detail = response.json().get("detail", "Login failed")
        except Exception:
            detail = f"HTTP {response.status_code}"
        return False, detail

    def sign_in(
        self,
        email: str,
        password: str,
        *,
        institute_id: Optional[int] = None,
        institute_slug: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_email = (email or "").strip().lower()
        if not cleaned_email:
            raise ValueError("Email is required")
        if not password:
            raise ValueError("Password is required")

        data = self._auth_api.login_user(
            email=cleaned_email,
            password=password,
            institute_id=institute_id,
            institute_slug=institute_slug,
        )

        if data.get("requires_institute_selection"):
            institutes = data.get("institutes")
            selection_token = data.get("selection_token")
            if not isinstance(selection_token, str) or not selection_token.strip():
                raise AuthenticationError("Missing selection_token in login response")
            if not isinstance(institutes, list) or not institutes:
                raise AuthenticationError("No eligible institutes returned for selection")
            return {
                "status": "select_institute",
                "selection_token": selection_token,
                "institutes": institutes,
            }

        return self._finalize_tenant_token(data)

    def select_institute(self, *, selection_token: str, institute_id: int) -> dict[str, Any]:
        if isinstance(institute_id, bool) or not isinstance(institute_id, int) or institute_id <= 0:
            raise ValueError("Valid institute_id is required")

        data = self._auth_api.select_institute(
            selection_token=selection_token,
            institute_id=institute_id,
        )
        return self._finalize_tenant_token(data, expected_institute_id=institute_id)

    def _finalize_tenant_token(
        self,
        token_payload: dict[str, Any],
        *,
        expected_institute_id: Optional[int] = None,
    ) -> dict[str, Any]:
        access_token = token_payload.get("access_token")
        scope = token_payload.get("scope")
        institute_id = token_payload.get("institute_id")
        role = token_payload.get("role")

        if not isinstance(access_token, str) or not access_token.strip():
            raise AuthenticationError("Missing access_token in authentication response")
        if scope != "tenant" or institute_id is None:
            raise AuthForbiddenError(
                "Tenant-scoped institute membership is required for desktop admin operations",
                status_code=403,
            )
        if expected_institute_id is not None and institute_id != expected_institute_id:
            raise AuthenticationError("Selected institute mismatch in token response")

        me = self._auth_api.get_me(access_token=access_token)
        if me.get("scope") != "tenant" or me.get("institute_id") != institute_id:
            raise AuthenticationError("Token tenant scope could not be verified")

        user_info = {
            "id": me.get("id"),
            "name": me.get("name"),
            "email": me.get("email"),
            "scope": me.get("scope"),
            "institute_id": me.get("institute_id"),
            "institute_name": me.get("institute_name"),
            "role": me.get("role") or role,
        }
        self._session.set(access_token, user_info)
        logger.info(
            "Human admin signed in for institute_id=%s role=%s",
            user_info["institute_id"],
            user_info["role"],
        )
        return {
            "status": "authenticated",
            "user": user_info,
        }

    def logout(self) -> None:
        """Clear in-memory human Session without touching device Keychain or SQLite."""
        self._session.clear()
        logger.info("Human admin session cleared")
