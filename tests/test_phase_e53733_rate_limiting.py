import asyncio
import json
import logging
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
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
from app.api.device_auth import reset_device_auth_rate_limiter
from app.api.device_sync import reset_device_sync_rate_limiter
from app.api.devices import reset_enroll_rate_limiter
from app.core.rate_limit import (
    InMemorySlidingWindowBackend,
    RedisSlidingWindowBackend,
    SlidingWindowRateLimiter,
    resolve_client_ip,
    validate_rate_limit_configuration,
)
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.database.session import get_db
from app.models.device import Device
from app.models.institute import Institute


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeRedisSortedSetClient:
    """Thread-safe in-memory simulation of the Redis Lua sliding-window script."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._zsets: dict[str, dict[str, int]] = {}
        self.ttls_ms: dict[str, int] = {}

    def eval(self, _script, _numkeys, key, now_ms, window_ms, limit, member):
        with self._lock:
            now_ms = int(now_ms)
            window_ms = int(window_ms)
            limit = int(limit)
            cutoff = now_ms - window_ms
            bucket = self._zsets.setdefault(key, {})
            for m in [m for m, score in bucket.items() if score <= cutoff]:
                del bucket[m]
            self.ttls_ms[key] = window_ms
            if len(bucket) >= limit:
                return 0
            bucket[member] = now_ms
            return 1


class _FailingRedisClient:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def eval(self, *args, **kwargs):
        raise self._exc


def _http_request(
    method: str,
    path: str,
    *,
    token: str = None,
    json_body: dict = None,
):
    headers = []
    body = b""
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.append((b"content-type", b"application/json"))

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
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        sent_body = False
        status_code = None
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
            elif message["type"] == "http.response.body":
                resp_body.extend(message.get("body", b""))

        await app.main.app(scope, receive, send)
        raw_text = resp_body.decode("utf-8")
        try:
            parsed = json.loads(raw_text) if raw_text else None
        except json.JSONDecodeError:
            parsed = raw_text
        return status_code, parsed

    return asyncio.run(_call())


class PhaseE53733RateLimitingUnitTests(unittest.TestCase):
    def test_01_sliding_window_expiry_and_empty_key_eviction(self):
        clock = _FakeClock(100.0)
        backend = InMemorySlidingWindowBackend(max_keys=50, clock=clock)

        self.assertTrue(backend.hit("k1", limit=2, window_seconds=10.0))
        self.assertTrue(backend.hit("k1", limit=2, window_seconds=10.0))
        self.assertFalse(backend.hit("k1", limit=2, window_seconds=10.0))
        self.assertEqual(backend.key_count(), 1)

        # Advance past window -> k1 expires and is evicted when another key triggers sweep or k1 is checked
        clock.advance(11.0)
        self.assertTrue(backend.hit("k1", limit=2, window_seconds=10.0))

        # Expire k1 again without hitting k1, then fill to max_keys to verify sweep removes empty k1
        clock.advance(11.0)
        backend_small = InMemorySlidingWindowBackend(max_keys=2, clock=clock)
        self.assertTrue(backend_small.hit("stale", limit=2, window_seconds=5.0))
        clock.advance(6.0)
        self.assertTrue(backend_small.hit("fresh-1", limit=2, window_seconds=5.0))
        self.assertTrue(backend_small.hit("fresh-2", limit=2, window_seconds=5.0))
        self.assertEqual(backend_small.key_count(), 2)
        self.assertNotIn("stale", backend_small._buckets)

    def test_02_max_keys_enforced_prevents_unbounded_growth(self):
        clock = _FakeClock(100.0)
        backend = InMemorySlidingWindowBackend(max_keys=5, clock=clock)
        for idx in range(25):
            self.assertTrue(backend.hit(f"ip-{idx}", limit=5, window_seconds=60.0))
            self.assertLessEqual(backend.key_count(), 5)
        self.assertEqual(backend.key_count(), 5)

    def test_03_in_memory_thread_safety(self):
        backend = InMemorySlidingWindowBackend(max_keys=100)
        barrier = threading.Barrier(12)

        def _worker():
            barrier.wait(timeout=5)
            return backend.hit("shared-key", limit=5, window_seconds=60.0)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = [f.result() for f in [pool.submit(_worker) for _ in range(12)]]

        self.assertEqual(results.count(True), 5)
        self.assertEqual(results.count(False), 7)

    def test_04_two_limiters_sharing_redis_enforce_combined_limit_and_ttl(self):
        clock = _FakeClock(2000.0)
        fake_redis = _FakeRedisSortedSetClient()
        worker_1 = SlidingWindowRateLimiter(
            name="device_auth_token",
            limit=3,
            window_seconds=60.0,
            detail="Too many authentication attempts. Please try again later.",
            backend=RedisSlidingWindowBackend(redis_client=fake_redis, clock=clock),
        )
        worker_2 = SlidingWindowRateLimiter(
            name="device_auth_token",
            limit=3,
            window_seconds=60.0,
            detail="Too many authentication attempts. Please try again later.",
            backend=RedisSlidingWindowBackend(redis_client=fake_redis, clock=clock),
        )

        # Interleaved requests across worker_1 and worker_2 share the 3-request budget
        worker_1.enforce("10.0.0.5:inst:dev")
        worker_2.enforce("10.0.0.5:inst:dev")
        worker_1.enforce("10.0.0.5:inst:dev")
        with self.assertRaises(HTTPException) as ctx:
            worker_2.enforce("10.0.0.5:inst:dev")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(fake_redis.ttls_ms.get("ratelimit:device_auth_token:10.0.0.5:inst:dev"), 60000)

        # Window expiry in Redis restores capacity
        clock.advance(61.0)
        worker_2.enforce("10.0.0.5:inst:dev")

    def test_05_redis_timeout_and_connection_failure_policies_and_no_secret_logs(self):
        for exc in (TimeoutError("timed out"), ConnectionError("redis://user:secret@host:6379/0")):
            # fail_open allows request and logs without secret URL
            open_limiter = SlidingWindowRateLimiter(
                name="sync",
                limit=5,
                window_seconds=60.0,
                detail="Too many requests",
                backend=RedisSlidingWindowBackend(redis_client=_FailingRedisClient(exc)),
                failure_policy="fail_open",
            )
            with self.assertLogs("app.core.rate_limit", level=logging.WARNING) as cm:
                open_limiter.enforce("dev-1")
            joined_logs = "\n".join(cm.output)
            self.assertNotIn("secret", joined_logs)
            self.assertNotIn("redis://", joined_logs)

            # fail_closed returns 503
            closed_limiter = SlidingWindowRateLimiter(
                name="sync",
                limit=5,
                window_seconds=60.0,
                detail="Too many requests",
                backend=RedisSlidingWindowBackend(redis_client=_FailingRedisClient(exc)),
                failure_policy="fail_closed",
            )
            with self.assertRaises(HTTPException) as ctx:
                closed_limiter.enforce("dev-1")
            self.assertEqual(ctx.exception.status_code, 503)

    def test_06_production_multi_worker_requires_shared_redis(self):
        with self.assertRaises(RuntimeError):
            validate_rate_limit_configuration(
                environment="production",
                web_concurrency=4,
                require_shared_rate_limit=False,
                redis_url=None,
            )
        with self.assertRaises(RuntimeError):
            validate_rate_limit_configuration(
                environment="production",
                web_concurrency=1,
                require_shared_rate_limit=True,
                redis_url=None,
            )
        # Valid when Redis is configured
        validate_rate_limit_configuration(
            environment="production",
            web_concurrency=4,
            require_shared_rate_limit=True,
            redis_url="redis://localhost:6379/0",
        )

    def test_07_trusted_and_untrusted_proxy_ip_resolution(self):
        def _req(direct_ip: str, xff: str = None):
            headers = {"x-forwarded-for": xff} if xff is not None else {}
            return SimpleNamespace(
                client=SimpleNamespace(host=direct_ip),
                headers=headers,
            )

        # Default (empty trusted proxies) ignores X-Forwarded-For
        self.assertEqual(
            resolve_client_ip(_req("203.0.113.10", "198.51.100.1"), trusted_proxy_cidrs=()),
            "203.0.113.10",
        )
        # Untrusted direct client cannot spoof X-Forwarded-For
        self.assertEqual(
            resolve_client_ip(
                _req("203.0.113.10", "198.51.100.1"),
                trusted_proxy_cidrs=("10.0.0.0/8",),
            ),
            "203.0.113.10",
        )
        # Trusted proxy uses rightmost untrusted hop (ignores spoofed leftmost IP)
        self.assertEqual(
            resolve_client_ip(
                _req("10.1.2.3", "1.2.3.4, 198.51.100.55, 10.9.9.9"),
                trusted_proxy_cidrs=("10.0.0.0/8",),
            ),
            "198.51.100.55",
        )

    def test_08_trusted_proxy_hops_resolution_and_spoofing_protection(self):
        def _req(direct_ip: str, xff: str = None):
            headers = {"x-forwarded-for": xff} if xff is not None else {}
            return SimpleNamespace(
                client=SimpleNamespace(host=direct_ip),
                headers=headers,
            )

        # Default zero-hop ignores X-Forwarded-For when CIDRs are empty
        self.assertEqual(
            resolve_client_ip(
                _req("203.0.113.10", "198.51.100.1"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=0,
            ),
            "203.0.113.10",
        )
        # 1 trusted hop extracts rightmost entry and ignores spoofed left entries
        self.assertEqual(
            resolve_client_ip(
                _req("100.64.0.1", "1.2.3.4, 198.51.100.22"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=1,
            ),
            "198.51.100.22",
        )
        # 2 trusted hops extracts 2nd from right and ignores spoofed left entries
        self.assertEqual(
            resolve_client_ip(
                _req("100.64.0.2", "9.9.9.9, 198.51.100.33, 44.226.1.5"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=2,
            ),
            "198.51.100.33",
        )
        # Missing or shorter-than-configured chain fails safely to direct_ip
        self.assertEqual(
            resolve_client_ip(
                _req("100.64.0.2", None),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=2,
            ),
            "100.64.0.2",
        )
        self.assertEqual(
            resolve_client_ip(
                _req("100.64.0.2", "198.51.100.33"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=2,
            ),
            "100.64.0.2",
        )
        # Malformed IP in tail fails safely to direct_ip
        self.assertEqual(
            resolve_client_ip(
                _req("100.64.0.2", "not-an-ip, 44.226.1.5"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=2,
            ),
            "100.64.0.2",
        )
        # Negative hop count rejected
        with self.assertRaises(ValueError):
            resolve_client_ip(
                _req("100.64.0.2", "198.51.100.1"),
                trusted_proxy_cidrs=(),
                trusted_proxy_hops=-1,
            )


class PhaseE53733EndpointRateLimitCompatibilityTests(unittest.TestCase):
    def setUp(self):
        reset_device_auth_rate_limiter()
        reset_enroll_rate_limiter()
        reset_device_sync_rate_limiter()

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
            name="RL Inst",
            slug="rl-inst",
            email="rl@example.invalid",
            timezone="UTC",
            status="APPROVED",
        )
        self.db.add(inst)
        self.db.flush()
        self.secret, sec_hash = generate_secure_token()
        dev = Device(
            institute_id=inst.id,
            device_name="RL Gate",
            device_identifier="RL-GATE-1",
            credential_hash=sec_hash,
            credential_version=1,
            status="ACTIVE",
        )
        self.db.add(dev)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        app.main.app.dependency_overrides.clear()
        self.engine.dispose()
        reset_device_auth_rate_limiter()
        reset_enroll_rate_limiter()
        reset_device_sync_rate_limiter()

    def test_08_endpoint_limits_and_429_responses_preserved(self):
        # 1. Device enrollment limit: 10 / 60s
        for _ in range(10):
            st, _ = _http_request(
                "POST",
                "/api/v1/devices/enroll",
                json_body={
                    "enrollment_code": "nonexistent-code-123456",
                    "device_name": "Gate",
                    "device_identifier": "G-1",
                },
            )
            self.assertEqual(st, 404)
        st_429, body_429 = _http_request(
            "POST",
            "/api/v1/devices/enroll",
            json_body={
                "enrollment_code": "nonexistent-code-123456",
                "device_name": "Gate",
                "device_identifier": "G-1",
            },
        )
        self.assertEqual(st_429, 429)
        self.assertEqual(body_429["detail"], "Too many enrollment attempts. Please try again later.")

        # 2. Device token auth limit: 20 / 60s
        token = None
        for _ in range(20):
            st, body = _http_request(
                "POST",
                "/api/v1/device/auth/token",
                json_body={
                    "institute_slug": "rl-inst",
                    "device_identifier": "RL-GATE-1",
                    "device_secret": self.secret,
                },
            )
            self.assertEqual(st, 200)
            token = body["access_token"]
        st_tok_429, body_tok_429 = _http_request(
            "POST",
            "/api/v1/device/auth/token",
            json_body={
                "institute_slug": "rl-inst",
                "device_identifier": "RL-GATE-1",
                "device_secret": self.secret,
            },
        )
        self.assertEqual(st_tok_429, 429)
        self.assertEqual(
            body_tok_429["detail"],
            "Too many authentication attempts. Please try again later.",
        )

        # 3. Device sync limit: 60 / 60s
        for _ in range(60):
            st, _ = _http_request(
                "GET",
                "/api/v1/device/students/snapshot",
                token=token,
            )
            self.assertEqual(st, 200)
        st_sync_429, body_sync_429 = _http_request(
            "GET",
            "/api/v1/device/students/snapshot",
            token=token,
        )
        self.assertEqual(st_sync_429, 429)
        self.assertEqual(
            body_sync_429["detail"],
            "Too many synchronization requests. Please slow down.",
        )


if __name__ == "__main__":
    unittest.main()
