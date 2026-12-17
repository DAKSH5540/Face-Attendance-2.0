import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("ALGORITHM", "HS256")
os.environ.setdefault("ACCESS_TOKEN_EXPIRE_MINUTES", "30")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test_register_rate_limit_unused.db")

import app.main  # noqa: E402
from app.api.auth import (  # noqa: E402
    _register_rate_limiter,
    reset_register_rate_limiter,
)
from app.core.rate_limit import SlidingWindowRateLimiter  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402


def _asgi_post(
    path: str,
    payload: dict,
    *,
    client_ip: str = "203.0.113.50",
    extra_headers: Optional[dict[str, str]] = None,
):
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("utf-8")),
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    async def _call():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        resp_status = 500
        chunks: list[bytes] = []

        async def send(msg):
            nonlocal resp_status
            if msg["type"] == "http.response.start":
                resp_status = msg["status"]
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": (client_ip, 12345),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        return resp_status, json.loads(b"".join(chunks).decode("utf-8"))

    return asyncio.run(_call())


class _FailingBackend:
    def hit(self, key: str, limit: int, window_seconds: float) -> bool:
        raise ConnectionError("Redis unavailable")


class TestRegisterInstituteRateLimit(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = SessionLocal()

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        app.main.app.dependency_overrides[get_db] = override_get_db
        reset_register_rate_limiter()

    def tearDown(self):
        reset_register_rate_limiter()
        app.main.app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def _payload(self, idx: int) -> dict:
        return {
            "name": f"Institute {idx}",
            "slug": f"inst-{idx}",
            "email": f"office{idx}@example.com",
            "timezone": "Asia/Kolkata",
            "admin": {
                "name": f"Admin {idx}",
                "email": f"admin{idx}@example.com",
                "password": "StrongPassword123!",
            },
        }

    def test_01_register_rate_limit_enforced_per_ip_and_disabled_email_handled(self):
        with patch("app.core.config.EMAIL_PROVIDER", "disabled"), patch.object(
            _register_rate_limiter, "limit", 2
        ):
            st1, body1 = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(1),
                client_ip="198.51.100.10",
            )
            self.assertEqual(st1, 201)
            self.assertEqual(body1["status"], "PENDING")
            self.assertEqual(body1["email_delivery_status"], "PENDING_DELIVERY")

            st2, _ = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(2),
                client_ip="198.51.100.10",
            )
            self.assertEqual(st2, 201)

            # 3rd attempt from same IP returns 429
            st3, body3 = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(3),
                client_ip="198.51.100.10",
            )
            self.assertEqual(st3, 429)
            self.assertIn("Too many", body3["detail"])

            # Different IP is still allowed
            st4, _ = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(4),
                client_ip="198.51.100.11",
            )
            self.assertEqual(st4, 201)

    def test_02_register_fails_closed_when_shared_limiter_unavailable(self):
        failing_limiter = SlidingWindowRateLimiter(
            name="human_auth_register_institute",
            limit=5,
            window_seconds=300,
            failure_policy="fail_closed",
            backend=_FailingBackend(),
            detail="Too many institute registration attempts. Please try again later.",
        )
        with patch("app.api.auth._register_rate_limiter", failing_limiter):
            st, body = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(99),
                client_ip="198.51.100.20",
            )
            self.assertEqual(st, 503)
            self.assertNotIn("redis", body["detail"].lower())


    def test_03_verify_email_invalid_and_duplicate_slug_handling(self):
        st_dup1, _ = _asgi_post(
            "/api/v1/auth/register-institute",
            self._payload(10),
            client_ip="198.51.100.30",
        )
        self.assertEqual(st_dup1, 201)

        st_dup2, dup_body = _asgi_post(
            "/api/v1/auth/register-institute",
            self._payload(10),
            client_ip="198.51.100.31",
        )
        self.assertEqual(st_dup2, 409)
        self.assertIn("slug", dup_body["detail"].lower())

        st_bad_tok, bad_body = _asgi_post(
            "/api/v1/auth/verify-email",
            {"token": "nonexistent-token-value"},
            client_ip="198.51.100.30",
        )
        self.assertEqual(st_bad_tok, 400)
        self.assertIn("Invalid or expired", bad_body["detail"])

    def test_04_resend_verification_uniform_response_and_disabled_email(self):
        # Unknown vs existing unverified email return identical generic 200 message when email enabled
        st_reg, _ = _asgi_post(
            "/api/v1/auth/register-institute",
            self._payload(20),
            client_ip="198.51.100.40",
        )
        self.assertEqual(st_reg, 201)

        st_unk, body_unk = _asgi_post(
            "/api/v1/auth/resend-verification",
            {"email": "nobody@example.com"},
            client_ip="198.51.100.40",
        )
        st_ex, body_ex = _asgi_post(
            "/api/v1/auth/resend-verification",
            {"email": "admin20@example.com"},
            client_ip="198.51.100.40",
        )
        self.assertEqual(st_unk, 200)
        self.assertEqual(st_ex, 200)
        self.assertEqual(body_unk["message"], body_ex["message"])

        # Disabled email provider returns 503 when send is attempted past cooldown
        from datetime import datetime, timedelta, timezone
        from app.models.email_verification_token import EmailVerificationToken

        self.db.query(EmailVerificationToken).update(
            {
                EmailVerificationToken.created_at: datetime.now(timezone.utc)
                - timedelta(minutes=5)
            }
        )
        self.db.commit()

        with patch("app.core.config.EMAIL_PROVIDER", "disabled"):
            st_dis, body_dis = _asgi_post(
                "/api/v1/auth/resend-verification",
                {"email": "admin20@example.com"},
                client_ip="198.51.100.40",
            )
            self.assertEqual(st_dis, 503)
            self.assertIn("unavailable", body_dis["detail"].lower())

    def test_05_two_clients_behind_trusted_proxy_hops_have_independent_429_buckets(self):
        with (
            patch("app.core.rate_limit.TRUSTED_PROXY_CIDRS", ()),
            patch("app.core.rate_limit.TRUSTED_PROXY_HOPS", 2),
            patch.object(_register_rate_limiter, "limit", 1),
        ):
            # Client A through same proxy IP 100.64.0.99 + egress hop 44.226.1.5
            st_a1, _ = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(30),
                client_ip="100.64.0.99",
                extra_headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.70, 44.226.1.5"},
            )
            self.assertEqual(st_a1, 201)

            # Client A spoofs left-side IP but keeps same real IP -> still 429
            st_a2, _ = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(31),
                client_ip="100.64.0.99",
                extra_headers={"X-Forwarded-For": "8.8.8.8, 198.51.100.70, 44.226.1.5"},
            )
            self.assertEqual(st_a2, 429)

            # Client B through exact same proxy IPs gets its own independent bucket -> 201
            st_b1, _ = _asgi_post(
                "/api/v1/auth/register-institute",
                self._payload(32),
                client_ip="100.64.0.99",
                extra_headers={"X-Forwarded-For": "198.51.100.71, 44.226.1.5"},
            )
            self.assertEqual(st_b1, 201)

if __name__ == "__main__":
    unittest.main()
