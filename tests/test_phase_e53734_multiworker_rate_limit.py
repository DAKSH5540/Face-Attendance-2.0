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

from app.core.rate_limit import (
    InMemorySlidingWindowBackend,
    RedisSlidingWindowBackend,
    SlidingWindowRateLimiter,
    resolve_client_ip,
)


class _FakeClock:
    def __init__(self, initial: float = 5000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _SharedFakeRedisClient:
    """Thread-safe shared Redis simulation supporting atomic Lua sliding-window calls."""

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


class _RecoverableRedisClient:
    """Fake Redis client that can toggle between failing and healthy states."""

    def __init__(self, inner: _SharedFakeRedisClient) -> None:
        self.inner = inner
        self.failure: Exception = None

    def eval(self, *args, **kwargs):
        if self.failure is not None:
            raise self.failure
        return self.inner.eval(*args, **kwargs)


class PhaseE53734MultiWorkerRateLimitTests(unittest.TestCase):
    def _make_pair(self, name: str, limit: int, window_seconds: float, store, clock):
        w1 = SlidingWindowRateLimiter(
            name=name,
            limit=limit,
            window_seconds=window_seconds,
            detail=f"Rate limit exceeded for {name}",
            backend=RedisSlidingWindowBackend(redis_client=store, clock=clock),
        )
        w2 = SlidingWindowRateLimiter(
            name=name,
            limit=limit,
            window_seconds=window_seconds,
            detail=f"Rate limit exceeded for {name}",
            backend=RedisSlidingWindowBackend(redis_client=store, clock=clock),
        )
        return w1, w2

    def test_01_shared_redis_combined_limits_for_auth_enroll_and_sync(self):
        clock = _FakeClock(1000.0)
        store = _SharedFakeRedisClient()

        # 1. Token auth: 20 / 60s across two workers
        auth_w1, auth_w2 = self._make_pair("device_auth_token", 20, 60.0, store, clock)
        for i in range(20):
            (auth_w1 if i % 2 == 0 else auth_w2).enforce("192.0.2.10:inst:dev1")
        with self.assertRaises(HTTPException) as ctx:
            auth_w2.enforce("192.0.2.10:inst:dev1")
        self.assertEqual(ctx.exception.status_code, 429)

        # 2. Enrollment: 10 / 60s across two workers
        enr_w1, enr_w2 = self._make_pair("device_enroll", 10, 60.0, store, clock)
        for i in range(10):
            (enr_w1 if i % 2 == 0 else enr_w2).enforce("192.0.2.10")
        with self.assertRaises(HTTPException) as ctx_enr:
            enr_w1.enforce("192.0.2.10")
        self.assertEqual(ctx_enr.exception.status_code, 429)

        # 3. Sync: 60 / 60s across two workers
        sync_w1, sync_w2 = self._make_pair("device_sync", 60, 60.0, store, clock)
        for i in range(60):
            (sync_w1 if i % 2 == 0 else sync_w2).enforce("42")
        with self.assertRaises(HTTPException) as ctx_sync:
            sync_w2.enforce("42")
        self.assertEqual(ctx_sync.exception.status_code, 429)

    def test_02_atomic_concurrent_updates_window_expiry_and_restart_persistence(self):
        clock = _FakeClock(2000.0)
        store = _SharedFakeRedisClient()
        w1, w2 = self._make_pair("device_enroll", 10, 60.0, store, clock)

        barrier = threading.Barrier(24)

        def _hit(idx: int) -> bool:
            barrier.wait(timeout=5)
            limiter = w1 if idx % 2 == 0 else w2
            try:
                limiter.enforce("concurrent-ip")
                return True
            except HTTPException as exc:
                if exc.status_code == 429:
                    return False
                raise

        with ThreadPoolExecutor(max_workers=24) as pool:
            results = [f.result() for f in [pool.submit(_hit, i) for i in range(24)]]

        self.assertEqual(results.count(True), 10)
        self.assertEqual(results.count(False), 14)

        # Simulated application restart: brand-new limiter instance pointing to same Redis
        restarted_worker = SlidingWindowRateLimiter(
            name="device_enroll",
            limit=10,
            window_seconds=60.0,
            detail="Rate limit exceeded",
            backend=RedisSlidingWindowBackend(redis_client=store, clock=clock),
        )
        with self.assertRaises(HTTPException) as ctx:
            restarted_worker.enforce("concurrent-ip")
        self.assertEqual(ctx.exception.status_code, 429)

        # Window expiration restores full quota
        clock.advance(61.0)
        restarted_worker.enforce("concurrent-ip")

    def test_03_redis_failures_policies_recovery_and_no_secret_leak(self):
        clock = _FakeClock(3000.0)
        inner = _SharedFakeRedisClient()
        client = _RecoverableRedisClient(inner)

        failures = (
            TimeoutError("redis://user:supersecret@10.0.0.1:6379/0 timed out"),
            ConnectionRefusedError("Connection refused to redis://:secret@redis:6379/0"),
            RuntimeError("ERR Redis command failed"),
        )

        for exc in failures:
            client.failure = exc
            open_lim = SlidingWindowRateLimiter(
                name="device_auth_token",
                limit=2,
                window_seconds=60.0,
                detail="Too many requests",
                backend=RedisSlidingWindowBackend(redis_client=client, clock=clock),
                failure_policy="fail_open",
            )
            with self.assertLogs("app.core.rate_limit", level=logging.WARNING) as cm:
                open_lim.enforce("k-open")
            log_text = "\n".join(cm.output)
            self.assertNotIn("supersecret", log_text)
            self.assertNotIn("redis://", log_text)

            closed_lim = SlidingWindowRateLimiter(
                name="device_auth_token",
                limit=2,
                window_seconds=60.0,
                detail="Too many requests",
                backend=RedisSlidingWindowBackend(redis_client=client, clock=clock),
                failure_policy="fail_closed",
            )
            with self.assertRaises(HTTPException) as ctx:
                closed_lim.enforce("k-closed")
            self.assertEqual(ctx.exception.status_code, 503)

        # Recovery after Redis becomes available again
        client.failure = None
        recovered = SlidingWindowRateLimiter(
            name="device_auth_token",
            limit=2,
            window_seconds=60.0,
            detail="Too many requests",
            backend=RedisSlidingWindowBackend(redis_client=client, clock=clock),
            failure_policy="fail_closed",
        )
        recovered.enforce("k-rec")
        recovered.enforce("k-rec")
        with self.assertRaises(HTTPException) as ctx_429:
            recovered.enforce("k-rec")
        self.assertEqual(ctx_429.exception.status_code, 429)

    def test_04_trusted_proxy_ipv4_ipv6_spoofing_and_malformed_headers(self):
        def _req(direct_ip: str, xff: str = None):
            headers = {"X-Forwarded-For": xff} if xff is not None else {}
            return SimpleNamespace(
                client=SimpleNamespace(host=direct_ip),
                headers=headers,
            )

        # Direct client without XFF
        self.assertEqual(resolve_client_ip(_req("198.51.100.2"), ()), "198.51.100.2")

        # Untrusted client trying to spoof XFF
        self.assertEqual(
            resolve_client_ip(
                _req("198.51.100.2", "1.1.1.1"),
                trusted_proxy_cidrs=("10.0.0.0/8", "fd00::/8"),
            ),
            "198.51.100.2",
        )

        # IPv4 trusted proxy with multiple XFF hops (spoofed leftmost + real + proxy)
        self.assertEqual(
            resolve_client_ip(
                _req("10.1.2.3", "8.8.8.8, 203.0.113.77, 10.4.5.6"),
                trusted_proxy_cidrs=("10.0.0.0/8",),
            ),
            "203.0.113.77",
        )

        # IPv6 trusted proxy CIDR
        self.assertEqual(
            resolve_client_ip(
                _req("fd00::10", "2001:db8::99, fd00::20"),
                trusted_proxy_cidrs=("fd00::/8",),
            ),
            "2001:db8::99",
        )

        # Malformed X-Forwarded-For falls back safely without crashing
        self.assertEqual(
            resolve_client_ip(
                _req("10.1.2.3", "1.2.3.4, not-an-ip, 10.9.9.9"),
                trusted_proxy_cidrs=("10.0.0.0/8",),
            ),
            "10.9.9.9",
        )

    def test_05_in_memory_backend_bounded_eviction_and_concurrency(self):
        clock = _FakeClock(4000.0)
        backend = InMemorySlidingWindowBackend(max_keys=25, clock=clock)

        # 500 unique keys must never exceed max_keys=25
        for idx in range(500):
            self.assertTrue(backend.hit(f"attacker-key-{idx}", limit=5, window_seconds=60.0))
            self.assertLessEqual(backend.key_count(), 25)
        self.assertEqual(backend.key_count(), 25)

        # Concurrent hits on bounded backend
        barrier = threading.Barrier(16)

        def _hit():
            barrier.wait(timeout=5)
            return backend.hit("hot-key", limit=6, window_seconds=60.0)

        with ThreadPoolExecutor(max_workers=16) as pool:
            res = [f.result() for f in [pool.submit(_hit) for _ in range(16)]]
        self.assertEqual(res.count(True), 6)
        self.assertEqual(res.count(False), 10)

        # Expiry + empty-key deletion
        clock.advance(61.0)
        self.assertTrue(backend.hit("hot-key", limit=6, window_seconds=60.0))


if __name__ == "__main__":
    unittest.main()
