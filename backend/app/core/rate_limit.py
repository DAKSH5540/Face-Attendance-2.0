import ipaddress
import logging
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Optional, Protocol, Sequence, Union
from uuid import uuid4

from app.core.config import (
    ENVIRONMENT,
    RATE_LIMIT_FAILURE_POLICY,
    RATE_LIMIT_MAX_KEYS,
    REDIS_CONNECT_TIMEOUT_SECONDS,
    REDIS_URL,
    REQUIRE_SHARED_RATE_LIMIT,
    TRUSTED_PROXY_CIDRS,
    TRUSTED_PROXY_HOPS,
    WEB_CONCURRENCY,
)
from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)

_Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= limit then
    redis.call('PEXPIRE', key, window_ms)
    return 0
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return 1
"""


def parse_trusted_proxy_cidrs(
    cidrs: Optional[Sequence[Union[str, _Network]]],
) -> tuple[_Network, ...]:
    """Parse CIDR strings or network objects into validated IPv4/IPv6 networks."""
    if not cidrs:
        return ()
    parsed: list[_Network] = []
    for item in cidrs:
        if isinstance(item, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            parsed.append(item)
        else:
            parsed.append(ipaddress.ip_network(str(item).strip(), strict=False))
    return tuple(parsed)


def _is_ip_in_networks(ip_str: str, networks: tuple[_Network, ...]) -> bool:
    if not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def resolve_client_ip(
    request: Request,
    trusted_proxy_cidrs: Optional[Sequence[Union[str, _Network]]] = None,
    trusted_proxy_hops: Optional[int] = None,
) -> str:
    """Resolve client IP safely, trusting X-Forwarded-For only from configured proxies."""
    direct_ip = (
        request.client.host.strip()
        if request.client and request.client.host
        else "unknown"
    )
    networks = parse_trusted_proxy_cidrs(
        TRUSTED_PROXY_CIDRS if trusted_proxy_cidrs is None else trusted_proxy_cidrs
    )
    hops_count = (
        TRUSTED_PROXY_HOPS if trusted_proxy_hops is None else trusted_proxy_hops
    )
    if hops_count < 0:
        raise ValueError("trusted_proxy_hops must be a non-negative integer.")

    use_cidr_trust = bool(networks)
    if use_cidr_trust and not _is_ip_in_networks(direct_ip, networks):
        return direct_ip

    if not use_cidr_trust and hops_count == 0:
        return direct_ip

    xff = request.headers.get("x-forwarded-for") or request.headers.get(
        "X-Forwarded-For"
    )
    if not xff:
        return direct_ip

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    if not hops:
        return direct_ip

    if use_cidr_trust:
        last_valid = direct_ip
        for hop in reversed(hops):
            try:
                addr = ipaddress.ip_address(hop)
            except ValueError:
                return last_valid
            hop_str = str(addr)
            if _is_ip_in_networks(hop_str, networks):
                last_valid = hop_str
                continue
            return hop_str
        return last_valid

    # Explicit managed-proxy hop mode (when TRUSTED_PROXY_CIDRS is empty and hops_count > 0)
    if len(hops) < hops_count:
        return direct_ip

    tail = hops[-hops_count:]
    validated: list[str] = []
    for hop in tail:
        try:
            validated.append(str(ipaddress.ip_address(hop)))
        except ValueError:
            return direct_ip
    return validated[0]


class RateLimitBackend(Protocol):
    def hit(self, key: str, limit: int, window_seconds: float) -> bool:
        """Record a hit if under limit; return True if allowed, False if limited."""

    def reset(self) -> None:
        """Clear rate-limit state (used for isolated tests)."""


class InMemorySlidingWindowBackend:
    """Thread-safe, bounded sliding-window rate-limit backend with empty-key eviction."""

    def __init__(
        self,
        *,
        max_keys: int = RATE_LIMIT_MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_keys <= 0:
            raise ValueError("max_keys must be a positive integer")
        self.max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune_key_locked(self, key: str, cutoff: float) -> None:
        bucket = self._buckets.get(key)
        if bucket is None:
            return
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            del self._buckets[key]

    def _evict_expired_locked(self, cutoff: float, limit_scan: int = 64) -> None:
        scanned = 0
        for key in list(self._buckets.keys()):
            if scanned >= limit_scan:
                break
            scanned += 1
            self._prune_key_locked(key, cutoff)

    def hit(self, key: str, limit: int, window_seconds: float) -> bool:
        now = self._clock()
        cutoff = now - window_seconds
        with self._lock:
            self._prune_key_locked(key, cutoff)
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_keys:
                    self._evict_expired_locked(cutoff)
                while len(self._buckets) >= self.max_keys:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True

    def key_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class RedisSlidingWindowBackend:
    """Atomic Redis sliding-window rate-limit backend using sorted sets and Lua."""

    def __init__(
        self,
        *,
        redis_url: Optional[str] = None,
        redis_client: Optional[Any] = None,
        connect_timeout_seconds: float = REDIS_CONNECT_TIMEOUT_SECONDS,
        key_prefix: str = "ratelimit",
        clock: Callable[[], float] = time.time,
    ) -> None:
        if redis_client is not None:
            self._client = redis_client
        else:
            if not redis_url:
                raise ValueError("redis_url is required when redis_client is not supplied")
            import redis  # Optional dependency unless REDIS_URL is configured

            self._client = redis.Redis.from_url(
                redis_url,
                socket_connect_timeout=connect_timeout_seconds,
                socket_timeout=connect_timeout_seconds,
                decode_responses=False,
            )
        self._key_prefix = key_prefix
        self._clock = clock

    def hit(self, key: str, limit: int, window_seconds: float) -> bool:
        now_ms = int(self._clock() * 1000)
        window_ms = max(1, int(window_seconds * 1000))
        redis_key = f"{self._key_prefix}:{key}"
        member = f"{now_ms}:{uuid4().hex}"
        allowed = self._client.eval(
            _SLIDING_WINDOW_LUA,
            1,
            redis_key,
            now_ms,
            window_ms,
            limit,
            member,
        )
        return bool(int(allowed))

    def reset(self) -> None:
        # Never flush an entire shared Redis instance; tests using fake Redis can clear their store.
        pass


def validate_rate_limit_configuration(
    *,
    environment: str = ENVIRONMENT,
    web_concurrency: int = WEB_CONCURRENCY,
    require_shared_rate_limit: bool = REQUIRE_SHARED_RATE_LIMIT,
    redis_url: Optional[str] = REDIS_URL,
    has_shared_backend: bool = False,
) -> None:
    """Reject silent process-local rate limiting in production multi-worker mode."""
    if environment == "production" and (
        web_concurrency > 1 or require_shared_rate_limit
    ):
        if not redis_url and not has_shared_backend:
            raise RuntimeError(
                "Shared Redis rate limiting (REDIS_URL) is required for production multi-worker deployments."
            )


class SlidingWindowRateLimiter:
    """Reusable rate limiter supporting bounded in-memory or shared Redis backends."""

    def __init__(
        self,
        *,
        name: str,
        limit: int,
        window_seconds: float,
        detail: str,
        backend: Optional[RateLimitBackend] = None,
        failure_policy: str = RATE_LIMIT_FAILURE_POLICY,
        max_keys: int = RATE_LIMIT_MAX_KEYS,
    ) -> None:
        if failure_policy not in ("fail_open", "fail_closed"):
            raise ValueError("failure_policy must be 'fail_open' or 'fail_closed'")
        self.name = name
        self.limit = limit
        self.window_seconds = window_seconds
        self.detail = detail
        self.failure_policy = failure_policy

        if backend is not None:
            self._backend = backend
        else:
            validate_rate_limit_configuration(has_shared_backend=False)
            if REDIS_URL:
                self._backend = RedisSlidingWindowBackend(
                    redis_url=REDIS_URL,
                    key_prefix=f"ratelimit:{name}",
                )
            else:
                self._backend = InMemorySlidingWindowBackend(max_keys=max_keys)

    @property
    def backend(self) -> RateLimitBackend:
        return self._backend

    def allow(self, key: str) -> bool:
        scoped_key = f"{self.name}:{key}"
        try:
            return self._backend.hit(scoped_key, self.limit, self.window_seconds)
        except Exception as exc:
            logger.warning(
                "Rate limiter '%s' backend error (%s); applying %s policy",
                self.name,
                type(exc).__name__,
                self.failure_policy,
            )
            if self.failure_policy == "fail_closed":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Rate limiting service temporarily unavailable.",
                )
            return True

    def enforce(self, key: str) -> None:
        if not self.allow(key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=self.detail,
            )

    def reset(self) -> None:
        self._backend.reset()
