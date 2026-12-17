import asyncio
import json
import logging
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine, text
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
from app.api import auth as auth_api
from app.api.auth import reset_login_rate_limiter
from app.core.config import DB_POOL_RECYCLE_SECONDS, DB_POOL_SIZE
from app.core.rate_limit import (
    InMemorySlidingWindowBackend,
    RedisSlidingWindowBackend,
    SlidingWindowRateLimiter,
)
from app.core.security import hash_password
from app.database.base import Base
from app.database.database import build_engine
from app.database.session import get_db
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FailingRedisClient:
    def eval(self, *args, **kwargs):
        raise ConnectionError("redis://user:secret@redis:6379/0 refused")


def _http_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str] = None,
    json_body: dict = None,
    client_host: str = "127.0.0.1",
):
    raw_headers = []
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("utf-8"), v.encode("utf-8")))
    body = b""
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))

    async def _call():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": raw_headers,
            "client": (client_host, 12345),
            "server": ("testserver", 80),
        }
        sent_body = False
        status_code = None
        resp_headers = {}
        resp_body = bytearray()

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                resp_headers.update(
                    {
                        k.decode("latin-1").lower(): v.decode("latin-1")
                        for k, v in message.get("headers", [])
                    }
                )
            elif message["type"] == "http.response.body":
                resp_body.extend(message.get("body", b""))

        await app.main.app(scope, receive, send)
        raw_text = resp_body.decode("utf-8")
        try:
            parsed = json.loads(raw_text) if raw_text else None
        except json.JSONDecodeError:
            parsed = raw_text
        return status_code, resp_headers, parsed

    return asyncio.run(_call())


class PhaseE5392WebSecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_login_rate_limiter()
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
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
        self.db = self.SessionLocal()
        inst = Institute(
            name="Hardening Inst",
            slug="hardening-inst",
            email="hardening@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.db.add(inst)
        self.db.flush()
        self.user_pw = "StrongPass123!"
        user = User(
            name="Hardening Admin",
            email="admin@hardening.test",
            password_hash=hash_password(self.user_pw),
            is_active=True,
            token_version=1,
        )
        self.db.add(user)
        self.db.flush()
        self.db.add(
            InstituteMembership(
                user_id=user.id,
                institute_id=inst.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
        )
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()
        reset_login_rate_limiter()

    def test_01_human_login_rate_limiting_expiry_and_per_ip_isolation(self):
        clock = _FakeClock(1000.0)
        limiter = SlidingWindowRateLimiter(
            name="human_auth_login",
            limit=3,
            window_seconds=60.0,
            detail="Too many login attempts. Please try again later.",
            backend=InMemorySlidingWindowBackend(max_keys=100, clock=clock),
        )
        with patch.object(auth_api, "_login_rate_limiter", limiter):
            # 3 attempts from IP A succeed (or return 401 for wrong pw)
            for i in range(3):
                st, _, body = _http_request(
                    "POST",
                    "/api/v1/auth/login",
                    json_body={"email": "admin@hardening.test", "password": self.user_pw},
                    client_host="203.0.113.1",
                )
                self.assertEqual(st, 200)
                self.assertIn("access_token", body)

            # 4th attempt from IP A returns 429
            st_429, _, body_429 = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "admin@hardening.test", "password": "wrong-password"},
                client_host="203.0.113.1",
            )
            self.assertEqual(st_429, 429)
            self.assertEqual(
                body_429["detail"],
                "Too many login attempts. Please try again later.",
            )

            # Different IP B is unaffected
            st_b, _, _ = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "admin@hardening.test", "password": self.user_pw},
                client_host="203.0.113.2",
            )
            self.assertEqual(st_b, 200)

            # Window expiration restores IP A capacity
            clock.advance(61.0)
            st_after, _, _ = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "admin@hardening.test", "password": self.user_pw},
                client_host="203.0.113.1",
            )
            self.assertEqual(st_after, 200)

    def test_02_login_rate_limiter_failure_policies_and_no_secret_logs(self):
        open_limiter = SlidingWindowRateLimiter(
            name="human_auth_login",
            limit=3,
            window_seconds=60.0,
            detail="Too many login attempts. Please try again later.",
            backend=RedisSlidingWindowBackend(redis_client=_FailingRedisClient()),
            failure_policy="fail_open",
        )
        with patch.object(auth_api, "_login_rate_limiter", open_limiter):
            with self.assertLogs("app.core.rate_limit", level=logging.WARNING) as cm:
                st, _, body = _http_request(
                    "POST",
                    "/api/v1/auth/login",
                    json_body={"email": "admin@hardening.test", "password": self.user_pw},
                )
            self.assertEqual(st, 200)
            logs = "\n".join(cm.output)
            self.assertNotIn(self.user_pw, logs)
            self.assertNotIn(body["access_token"], logs)
            self.assertNotIn("redis://", logs)

        closed_limiter = SlidingWindowRateLimiter(
            name="human_auth_login",
            limit=3,
            window_seconds=60.0,
            detail="Too many login attempts. Please try again later.",
            backend=RedisSlidingWindowBackend(redis_client=_FailingRedisClient()),
            failure_policy="fail_closed",
        )
        with patch.object(auth_api, "_login_rate_limiter", closed_limiter):
            st_503, _, _ = _http_request(
                "POST",
                "/api/v1/auth/login",
                json_body={"email": "admin@hardening.test", "password": self.user_pw},
            )
            self.assertEqual(st_503, 503)

    def test_03_cors_allowlist_and_disallowed_origins(self):
        # Allowed local origin
        st_ok, hdrs_ok, _ = _http_request(
            "OPTIONS",
            "/health",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs_ok.get("access-control-allow-origin"), "http://localhost:3000")
        self.assertEqual(hdrs_ok.get("access-control-allow-credentials"), "true")

        # Disallowed origin must not receive allow-origin header
        st_bad, hdrs_bad, _ = _http_request(
            "OPTIONS",
            "/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(st_bad, 400)
        self.assertNotIn("access-control-allow-origin", hdrs_bad)

    def test_04_security_headers_and_hsts_environment_gating(self):
        # Default development mode: security headers present, HSTS absent
        st, hdrs, _ = _http_request("GET", "/health")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "strict-origin-when-cross-origin")
        self.assertNotIn("strict-transport-security", hdrs)

        # Production + ENABLE_HSTS=True emits HSTS
        with patch.object(app.main, "ENABLE_HSTS", True), patch.object(
            app.main, "ENVIRONMENT", "production"
        ):
            st_p, hdrs_p, _ = _http_request("GET", "/health")
            self.assertEqual(st_p, 200)
            self.assertIn("max-age=", hdrs_p.get("strict-transport-security", ""))

    def test_05_database_engine_resilience_config(self):
        pg_engine = build_engine("postgresql+psycopg2://user:pass@localhost:5432/testdb")
        try:
            self.assertTrue(pg_engine.pool._pre_ping)
            self.assertEqual(pg_engine.pool.size(), DB_POOL_SIZE)
            self.assertEqual(pg_engine.pool._recycle, DB_POOL_RECYCLE_SECONDS)
        finally:
            pg_engine.dispose()

        sqlite_engine = build_engine("sqlite:///:memory:")
        try:
            self.assertTrue(sqlite_engine.pool._pre_ping)
        finally:
            sqlite_engine.dispose()

    def test_06_health_and_readiness_endpoints(self):
        # Liveness /health
        st_h, _, body_h = _http_request("GET", "/health")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, {"status": "ok"})

        # Readiness /ready when DB is healthy
        st_r, _, body_r = _http_request("GET", "/ready")
        self.assertEqual(st_r, 200)
        self.assertEqual(body_r["status"], "ready")
        self.assertEqual(body_r["database"], "ok")
        self.assertEqual(body_r["redis"], "not_required")
        self.assertIn("recovery_manifest", body_r)

        # Readiness /ready when DB fails -> 503 without exposing secrets/details
        class _BrokenDB:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("postgresql://secretuser:secretpass@db.internal/prod failed")

        def broken_get_db():
            yield _BrokenDB()

        app.main.app.dependency_overrides[get_db] = broken_get_db
        with self.assertLogs("app.main", level=logging.WARNING) as cm:
            st_fail, _, body_fail = _http_request("GET", "/ready")
        self.assertEqual(st_fail, 503)
        self.assertEqual(body_fail, {"status": "unavailable", "database": "unavailable"})
        self.assertNotIn("secretpass", json.dumps(body_fail))
        self.assertNotIn("secretpass", "\n".join(cm.output))

        # Restore healthy DB and test Redis readiness check when REDIS_URL is set
        def healthy_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = healthy_get_db
        with patch.object(app.main, "REDIS_URL", "redis://:secret@redis:6379/0"):
            with patch.object(app.main, "_check_redis_ready", return_value=True):
                st_rok, _, body_rok = _http_request("GET", "/ready")
                self.assertEqual(st_rok, 200)
                self.assertEqual(body_rok["status"], "ready")
                self.assertEqual(body_rok["database"], "ok")
                self.assertEqual(body_rok["redis"], "ok")
                self.assertIn("recovery_manifest", body_rok)

            with patch.object(
                app.main, "_check_redis_ready", side_effect=ConnectionError("redis://:secret@redis:6379/0")
            ):
                with self.assertLogs("app.main", level=logging.WARNING) as cm_red:
                    st_rfail, _, body_rfail = _http_request("GET", "/ready")
                self.assertEqual(st_rfail, 503)
                self.assertEqual(body_rfail["status"], "unavailable")
                self.assertEqual(body_rfail["database"], "ok")
                self.assertEqual(body_rfail["redis"], "unavailable")
                self.assertIn("recovery_manifest", body_rfail)
                self.assertNotIn("secret", "\n".join(cm_red.output))


if __name__ == "__main__":
    unittest.main()
