import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.main  # noqa: F401
from app.api.auth import reset_login_rate_limiter
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_db
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


def _http_request(
    method: str,
    path: str,
    *,
    headers_extra: list[tuple[bytes, bytes]] = None,
    json_body: dict = None,
):
    headers = list(headers_extra or [])
    body = b""
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.append((b"content-type", b"application/json"))

    async def _call():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        response_status = 500
        response_headers = []
        response_chunks = []

        async def send(message):
            nonlocal response_status, response_headers
            if message["type"] == "http.response.start":
                response_status = message["status"]
                response_headers = [
                    (k.decode("latin-1").lower(), v.decode("latin-1"))
                    for k, v in message.get("headers", [])
                ]
            elif message["type"] == "http.response.body":
                response_chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50005),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(response_chunks).decode("utf-8")
        return response_status, response_headers, json.loads(raw) if raw else None

    return asyncio.run(_call())


def _extract_cookies(response_headers: list[tuple[str, str]]) -> dict[str, tuple[str, str]]:
    cookies: dict[str, tuple[str, str]] = {}
    for name, val in response_headers:
        if name == "set-cookie":
            first = val.split(";", 1)[0]
            k, v = first.split("=", 1)
            cookies[k.strip()] = (v.strip(), val)
    return cookies


class TestStage5SecurityHardening(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db
        reset_login_rate_limiter()

        with self.SessionLocal() as db:
            inst = Institute(
                name="Sec Inst",
                slug="sec-inst",
                email="sec@example.com",
                status="APPROVED",
                timezone="UTC",
            )
            user = User(
                name="Sec Admin",
                email="admin@sec.edu",
                password_hash=hash_password("StrongPass123!"),
                is_active=True,
                is_platform_super_admin=False,
                requires_email_verification=False,
                token_version=1,
            )
            platform_user = User(
                name="Platform Super",
                email="super@platform.edu",
                password_hash=hash_password("SuperPass123!"),
                is_active=True,
                is_platform_super_admin=True,
                requires_email_verification=False,
                token_version=1,
            )
            db.add_all([inst, user, platform_user])
            db.flush()
            db.add(
                InstituteMembership(
                    user_id=user.id,
                    institute_id=inst.id,
                    role="INSTITUTE_ADMIN",
                    is_active=True,
                )
            )
            db.commit()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_httponly_cookie_login_csrf_protection_logout_and_headers(self):
        st, hdrs, _ = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": "admin@sec.edu", "password": "StrongPass123!"},
        )
        self.assertEqual(st, 200)

        hdr_map = {k: v for k, v in hdrs}
        self.assertEqual(hdr_map.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdr_map.get("x-frame-options"), "DENY")
        self.assertEqual(hdr_map.get("cache-control"), "no-store")
        self.assertIn("camera=()", hdr_map.get("permissions-policy", ""))

        cookies = _extract_cookies(hdrs)
        self.assertIn("fa_access_token", cookies)
        self.assertIn("fa_csrf_token", cookies)
        access_val, access_raw = cookies["fa_access_token"]
        csrf_val, csrf_raw = cookies["fa_csrf_token"]
        self.assertIn("httponly", access_raw.lower())
        self.assertNotIn("httponly", csrf_raw.lower())

        cookie_header = (
            b"cookie",
            f"fa_access_token={access_val}; fa_csrf_token={csrf_val}".encode("utf-8"),
        )

        # GET /me, /dashboard, and /attendance/summary/daily via HttpOnly cookie succeed
        st_me, _, me_body = _http_request("GET", "/api/v1/me", headers_extra=[cookie_header])
        self.assertEqual(st_me, 200)
        self.assertEqual(me_body["email"], "admin@sec.edu")
        self.assertEqual(me_body["scope"], "tenant")

        st_dash, _, _ = _http_request("GET", "/api/v1/dashboard", headers_extra=[cookie_header])
        self.assertEqual(st_dash, 200)

        st_sum, _, _ = _http_request(
            "GET", "/api/v1/attendance/summary/daily", headers_extra=[cookie_header]
        )
        self.assertEqual(st_sum, 200)

        # Institute admin cannot access platform endpoints
        st_plat_denied, _, _ = _http_request(
            "GET", "/api/v1/platform/institutes", headers_extra=[cookie_header]
        )
        self.assertEqual(st_plat_denied, 403)

        # POST via cookie WITHOUT X-CSRF-Token is blocked (403)
        st_nocsrf, _, _ = _http_request(
            "POST",
            "/api/v1/classes",
            headers_extra=[cookie_header],
            json_body={"name": "Class CSRF"},
        )
        self.assertEqual(st_nocsrf, 403)

        # POST via cookie WITH matching X-CSRF-Token succeeds (201)
        st_csrf, _, cls_body = _http_request(
            "POST",
            "/api/v1/classes",
            headers_extra=[
                cookie_header,
                (b"x-csrf-token", csrf_val.encode("utf-8")),
            ],
            json_body={"name": "Class CSRF"},
        )
        self.assertEqual(st_csrf, 201)
        self.assertEqual(cls_body["name"], "Class CSRF")

        # Device endpoints reject human HttpOnly cookies
        st_dev, _, _ = _http_request(
            "GET",
            "/api/v1/device/me",
            headers_extra=[cookie_header],
        )
        self.assertIn(st_dev, (401, 403))

        # Logout clears cookies
        st_out, out_hdrs, _ = _http_request(
            "POST",
            "/api/v1/auth/logout",
            headers_extra=[
                cookie_header,
                (b"x-csrf-token", csrf_val.encode("utf-8")),
            ],
        )
        self.assertEqual(st_out, 200)
        out_cookies = _extract_cookies(out_hdrs)
        self.assertEqual(out_cookies["fa_access_token"][0].strip('"'), "")
        self.assertIn("max-age=0", out_cookies["fa_access_token"][1].lower())

    def test_platform_super_admin_cookie_login_and_platform_access(self):
        st, hdrs, _ = _http_request(
            "POST",
            "/api/v1/auth/login",
            json_body={"email": "super@platform.edu", "password": "SuperPass123!"},
        )
        self.assertEqual(st, 200)
        cookies = _extract_cookies(hdrs)
        access_val = cookies["fa_access_token"][0]
        csrf_val = cookies["fa_csrf_token"][0]
        cookie_header = (
            b"cookie",
            f"fa_access_token={access_val}; fa_csrf_token={csrf_val}".encode("utf-8"),
        )
        st_me, _, me_body = _http_request("GET", "/api/v1/me", headers_extra=[cookie_header])
        self.assertEqual(st_me, 200)
        self.assertEqual(me_body["scope"], "platform")
        self.assertEqual(me_body["role"], "PLATFORM_SUPER_ADMIN")

        st_plat, _, _ = _http_request(
            "GET", "/api/v1/platform/institutes", headers_extra=[cookie_header]
        )
        self.assertEqual(st_plat, 200)

    def test_production_startup_rejects_weak_secret_key(self):
        env = dict(os.environ)
        env["ENVIRONMENT"] = "production"
        env["SECRET_KEY"] = "changeme"
        env["ALGORITHM"] = "HS256"
        env["ACCESS_TOKEN_EXPIRE_MINUTES"] = "30"
        env["PYTHONPATH"] = str(BACKEND_DIR)

        proc = subprocess.run(
            [sys.executable, "-c", "import app.core.config"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Production startup blocked", proc.stderr)


if __name__ == "__main__":
    unittest.main()
