"""分层令牌桶限流、来源校验、认证失败惩罚与请求体规整防护（rate_limit.py）。

【设计意图】
为 goldbach-web 提供零外部依赖、线程安全、内存有界的应用层安全防护与平滑令牌桶（Token Bucket）限流：
1. 按网络归组（IPv4 `/32`、IPv6 `/64`，解包 IPv4-mapped IPv6），避免 IPv6 主机位轮换绕过；
2. 按业务代价分层设桶（Git 子进程、搜索/图查询、认证挑战/找回、公开计数写入、Webhook、研究台、HTML 页面、只读 API 与静态资源），高成本路径叠加全局熔断桶；
3. 支持认证/验签失败惩罚桶（`auth_fail`），正常用户零消耗，暴力爆破快速触发 429；
4. 提供公开写面同站 `Origin` / `Sec-Fetch-Site` 校验、基础请求行/分帧防走私校验，以及去抖安全日志防止攻击打满磁盘；
5. 通过环境变量支持 `enforce` / `shadow` / `off` 瞬时切换与倍率/单桶调优，向 `/api/metrics` 暴露实时观测指标。
"""

from collections import Counter, OrderedDict
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import math
import os
import re
from threading import Lock
import time
from urllib.parse import urlsplit


MAX_REQUEST_TARGET_LENGTH = 4096
DEFAULT_MAX_KEYS = 16384
EVENT_DEBOUNCE_MAX_KEYS = 4096
EVENT_DEBOUNCE_SECONDS = 30.0

_PROBLEM_PREFIX_RE = re.compile(r"^/problems/[a-z]+(?:-[a-z]+)*(?=/|$)")
_STATIC_EXT_RE = re.compile(r"\.(?:js|mjs|css|svg|png|jpe?g|webp|ico|txt|woff2?)$", re.IGNORECASE)
_LOOPBACK_PROBE_PATHS = frozenset({"/health", "/api/metrics", "/release-status"})
_CI_SIGNED_DESK_PATHS = frozenset({
    "/api/desk/authorize",
    "/api/desk/pending",
    "/api/desk/published",
    "/api/desk/supersede",
    "/api/desk/diagnostic",
    "/api/desk/kernel-verified",
    "/api/desk/reward-receipt",
    "/api/desk/publication-window",
    "/api/desk/proof-siblings",
    "/api/desk/moderation-event",
    "/api/desk/assembly-next",
    "/api/desk/assembly-complete",
    "/api/desk/check-failed",
    "/api/desk/reward-cutoff",
})
_AUTH_CHALLENGE_PATHS = frozenset({
    "/api/desk/auth-challenge",
    "/api/desk/recover-challenge",
    "/api/desk/auth-device-start",
    "/api/desk/auth-device-poll",
    "/api/v1/admin/bootstrap",
})
_AUTH_VERIFY_PATHS = frozenset({
    "/api/desk/auth-verify",
    "/api/desk/recover",
})
_HEAVY_GIT_PATHS = frozenset({
    "/api/versions/diff",
    "/api/versions/source",
})
_SEARCH_GRAPH_PATHS = frozenset({
    "/api/task-search",
    "/api/graph/summary",
    "/api/graph/subgraph",
    "/api/records",
    "/api/record-manifest",
})
_AUTH_PROTECTED_PREFIXES = (
    "/api/v1/",
    "/api/verdict",
    "/api/desk/",
    "/internal/",
)
_KNOWN_MIRROR_APEX = {
    "goldbach.tech": ("movan.tech",),
}


@dataclass(frozen=True)
class TokenBucketPolicy:
    """One named token bucket tier (per-network, with optional global circuit-breaker)."""

    name: str
    capacity: float
    refill_rate: float
    max_keys: int = DEFAULT_MAX_KEYS
    global_capacity: float | None = None
    global_refill_rate: float | None = None


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a single token-bucket evaluation."""

    allowed: bool
    bucket: str
    limit: int
    remaining: int
    retry_after: int
    reset_after: int
    scope: str = "network"
    enforced: bool = False


def default_policies():
    """Return the default tiered token-bucket policies for goldbach-web."""
    return {
        # Git subprocess endpoints: very expensive CPU + process count.
        "heavy_git": TokenBucketPolicy(
            "heavy_git",
            capacity=12.0,
            refill_rate=1.5,
            global_capacity=36.0,
            global_refill_rate=6.0,
        ),
        # Uncached search, graph traversals, and paginated verdict reads.
        "search_graph": TokenBucketPolicy(
            "search_graph",
            capacity=30.0,
            refill_rate=5.0,
        ),
        # Stateless / device auth challenge issuers & bootstrap (Issue #138).
        "auth_challenge": TokenBucketPolicy(
            "auth_challenge",
            capacity=15.0,
            refill_rate=0.5,
        ),
        # Outbound GitHub Gist verification endpoints (guards 60/hr GitHub quota without cliff).
        "auth_verify": TokenBucketPolicy(
            "auth_verify",
            capacity=15.0,
            refill_rate=0.25,
            global_capacity=40.0,
            global_refill_rate=0.5,
        ),
        # Zhihu OAuth, account settings, community submissions, sponsor uploads.
        "zhihu_auth": TokenBucketPolicy(
            "zhihu_auth",
            capacity=30.0,
            refill_rate=2.0,
        ),
        # Afdian webhook: guards RSA signature verification CPU.
        "webhook_afdian": TokenBucketPolicy(
            "webhook_afdian",
            capacity=15.0,
            refill_rate=1.0,
            global_capacity=60.0,
            global_refill_rate=5.0,
        ),
        # Public counter writes (Issue #137).
        "public_track": TokenBucketPolicy(
            "public_track",
            capacity=20.0,
            refill_rate=0.5,
        ),
        "public_presence_new": TokenBucketPolicy(
            "public_presence_new",
            capacity=8.0,
            refill_rate=0.15,
        ),
        "public_presence_ping": TokenBucketPolicy(
            "public_presence_ping",
            capacity=30.0,
            refill_rate=1.0,
        ),
        "public_analytics": TokenBucketPolicy(
            "public_analytics",
            capacity=30.0,
            refill_rate=1.5,
        ),
        # Signed CI callbacks: generous for legitimate CI bursts; invalid signatures hit auth_fail.
        "ci_signed": TokenBucketPolicy(
            "ci_signed",
            capacity=300.0,
            refill_rate=60.0,
        ),
        # Contributor desk API: accommodates 128-worker fleets behind one NAT IP.
        "desk_api": TokenBucketPolicy(
            "desk_api",
            capacity=450.0,
            refill_rate=60.0,
        ),
        # Secondary tighter bucket for unauthenticated desk mutations / prepare-task.
        "desk_unauth": TokenBucketPolicy(
            "desk_unauth",
            capacity=25.0,
            refill_rate=2.0,
        ),
        # Control-plane writes (/api/v1/* excluding CI v4 webhooks and bootstrap).
        "control_plane_write": TokenBucketPolicy(
            "control_plane_write",
            capacity=60.0,
            refill_rate=8.0,
        ),
        # HTML pages (each GET triggers a synchronous SQLite page-view write).
        "page_html": TokenBucketPolicy(
            "page_html",
            capacity=45.0,
            refill_rate=6.0,
        ),
        # A home render also writes a page view. Keep repeated refreshes
        # independent of other navigation and of the task workers' API quota.
        "homepage": TokenBucketPolicy("homepage", capacity=20.0, refill_rate=1.0),
        # KiB of encoded /api/v1/tasks response bodies, per client network.
        # A burst accommodates full pagination; a 304 consumes no bandwidth.
        "task_list_kib": TokenBucketPolicy("task_list_kib", capacity=32768.0, refill_rate=256.0),
        # General read-only JSON APIs.
        "read_api": TokenBucketPolicy(
            "read_api",
            capacity=150.0,
            refill_rate=20.0,
        ),
        # Static assets, QR SVGs, CLI downloads, sponsor logos.
        "static_asset": TokenBucketPolicy(
            "static_asset",
            capacity=150.0,
            refill_rate=30.0,
        ),
        # Unknown paths / scanners / unsupported methods.
        "fallback": TokenBucketPolicy(
            "fallback",
            capacity=40.0,
            refill_rate=4.0,
        ),
        # Auth / HMAC failure penalty bucket: consumed only on 401/bad-sig responses.
        "auth_fail": TokenBucketPolicy(
            "auth_fail",
            capacity=20.0,
            refill_rate=0.25,
        ),
        # Throttles WARN event emission for frontend js-error reports (Issue #137).
        "js_error_warn": TokenBucketPolicy(
            "js_error_warn",
            capacity=3.0,
            refill_rate=0.1,
            global_capacity=12.0,
            global_refill_rate=0.2,
        ),
    }


def normalize_ip(ip_value):
    """Parse an IP object or string and unwrap IPv4-mapped IPv6 addresses."""
    if ip_value is None:
        return None
    if isinstance(ip_value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        addr = ip_value
    else:
        try:
            addr = ipaddress.ip_address(str(ip_value).strip())
        except ValueError:
            return None
    return getattr(addr, "ipv4_mapped", None) or addr


def client_network_key(ip_value, *, secret=None):
    """Group IPv4 by /32 and IPv6 by /64, matching Desk.network_key()."""
    addr = normalize_ip(ip_value)
    if addr is None:
        return "unknown"
    if addr.version == 4:
        network = str(addr)
    else:
        network = str(ipaddress.IPv6Network((addr, 64), strict=False))
    if secret:
        return hmac.new(secret, b"rl:" + network.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    return network


class TokenBucketPool:
    """Thread-safe, LRU-bounded per-key continuous token bucket with optional global cap."""

    def __init__(self, policy: TokenBucketPolicy, *, clock=time.monotonic):
        if policy.capacity <= 0 or policy.refill_rate <= 0:
            raise ValueError(f"Invalid token bucket policy {policy.name!r}: capacity and refill_rate must be > 0")
        if policy.global_capacity is not None and (
            policy.global_capacity <= 0 or not policy.global_refill_rate or policy.global_refill_rate <= 0
        ):
            raise ValueError(f"Invalid global token bucket policy {policy.name!r}")
        self.policy = policy
        self._clock = clock
        self._lock = Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._has_global = policy.global_capacity is not None
        self._global_tokens = float(policy.global_capacity) if self._has_global else 0.0
        self._global_updated = self._clock()

    @staticmethod
    def _refill(tokens, updated, now, capacity, refill_rate):
        elapsed = max(0.0, now - updated)
        return min(capacity, tokens + elapsed * refill_rate)

    @staticmethod
    def _seconds_until(deficit, refill_rate):
        if deficit <= 0.0:
            return 0
        return max(1, int(math.ceil(deficit / refill_rate)))

    def _evict_if_needed(self):
        max_keys = self.policy.max_keys
        while len(self._buckets) >= max_keys:
            self._buckets.popitem(last=False)

    def active_count(self):
        with self._lock:
            return len(self._buckets)

    def clear(self):
        with self._lock:
            self._buckets.clear()
            if self._has_global:
                self._global_tokens = float(self.policy.global_capacity)
                self._global_updated = self._clock()

    def peek_blocked(self, key: str, cost: float = 1.0, now: float | None = None) -> RateLimitDecision:
        """Check whether key is currently exhausted WITHOUT consuming tokens."""
        pol = self.policy
        ts = self._clock() if now is None else float(now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return RateLimitDecision(
                    allowed=True,
                    bucket=pol.name,
                    limit=int(pol.capacity),
                    remaining=int(pol.capacity),
                    retry_after=0,
                    reset_after=0,
                    scope="network",
                    enforced=False,
                )
            tokens = self._refill(entry[0], entry[1], ts, pol.capacity, pol.refill_rate)
            if tokens < cost:
                retry = self._seconds_until(cost - tokens, pol.refill_rate)
                reset = self._seconds_until(pol.capacity - tokens, pol.refill_rate)
                return RateLimitDecision(
                    allowed=False,
                    bucket=pol.name,
                    limit=int(pol.capacity),
                    remaining=0,
                    retry_after=retry,
                    reset_after=reset,
                    scope="network",
                    enforced=True,
                )
            # Bucket recovered enough; if full, opportunistically prune it.
            if tokens >= pol.capacity:
                self._buckets.pop(key, None)
            else:
                self._buckets[key] = (tokens, ts)
                self._buckets.move_to_end(key)
            reset = self._seconds_until(pol.capacity - tokens, pol.refill_rate)
            return RateLimitDecision(
                allowed=True,
                bucket=pol.name,
                limit=int(pol.capacity),
                remaining=int(tokens),
                retry_after=0,
                reset_after=reset,
                scope="network",
                enforced=False,
            )

    def consume(self, key: str, cost: float = 1.0, now: float | None = None) -> RateLimitDecision:
        """Atomically evaluate and consume `cost` tokens from per-key (and optional global) bucket."""
        pol = self.policy
        ts = self._clock() if now is None else float(now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                net_tokens = pol.capacity
            else:
                net_tokens = self._refill(entry[0], entry[1], ts, pol.capacity, pol.refill_rate)

            # Check per-network bucket first so one noisy IP cannot drain the global bucket.
            if net_tokens < cost:
                self._buckets[key] = (net_tokens, ts)
                self._buckets.move_to_end(key)
                retry = self._seconds_until(cost - net_tokens, pol.refill_rate)
                reset = self._seconds_until(pol.capacity - net_tokens, pol.refill_rate)
                return RateLimitDecision(
                    allowed=False,
                    bucket=pol.name,
                    limit=int(pol.capacity),
                    remaining=0,
                    retry_after=retry,
                    reset_after=reset,
                    scope="network",
                    enforced=True,
                )

            # Check optional global circuit-breaker bucket before committing per-network deduction.
            if self._has_global:
                g_tokens = self._refill(
                    self._global_tokens,
                    self._global_updated,
                    ts,
                    pol.global_capacity,
                    pol.global_refill_rate,
                )
                if g_tokens < cost:
                    self._global_tokens = g_tokens
                    self._global_updated = ts
                    retry = self._seconds_until(cost - g_tokens, pol.global_refill_rate)
                    reset = self._seconds_until(pol.global_capacity - g_tokens, pol.global_refill_rate)
                    return RateLimitDecision(
                        allowed=False,
                        bucket=pol.name,
                        limit=int(pol.global_capacity),
                        remaining=0,
                        retry_after=retry,
                        reset_after=reset,
                        scope="global",
                        enforced=True,
                    )
                self._global_tokens = g_tokens - cost
                self._global_updated = ts

            if entry is None:
                self._evict_if_needed()
            new_tokens = max(0.0, net_tokens - cost)
            self._buckets[key] = (new_tokens, ts)
            self._buckets.move_to_end(key)
            reset = self._seconds_until(pol.capacity - new_tokens, pol.refill_rate)
            return RateLimitDecision(
                allowed=True,
                bucket=pol.name,
                limit=int(pol.capacity),
                remaining=int(new_tokens),
                retry_after=0,
                reset_after=reset,
                scope="network",
                enforced=False,
            )


def _apex_host(hostname: str) -> str:
    host = hostname.strip().lower().rstrip(".")
    if host.startswith("www.") and host.count(".") >= 2:
        return host[4:]
    return host


def build_origin_policy(public_origin: str, extra_origins: str = ""):
    """Derive allowed same-site schemes and apex hosts from PUBLIC_ORIGIN + optional extras."""
    parsed = urlsplit((public_origin or "http://localhost").strip())
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "localhost").lower().rstrip(".")
    apex = _apex_host(host)
    apex_hosts = {apex}
    for mirror in _KNOWN_MIRROR_APEX.get(apex, ()):
        apex_hosts.add(mirror)
    schemes = {scheme} if scheme in {"http", "https"} else {"https"}
    if apex in {"localhost", "127.0.0.1", "::1"}:
        schemes.update({"http", "https"})
        apex_hosts.update({"localhost", "127.0.0.1"})

    for raw in (extra_origins or "").split(","):
        token = raw.strip()
        if not token:
            continue
        if "://" in token:
            ep = urlsplit(token)
            if ep.hostname:
                apex_hosts.add(_apex_host(ep.hostname))
            if ep.scheme in {"http", "https"}:
                schemes.add(ep.scheme.lower())
        else:
            cleaned = token.split(":", 1)[0].strip().lower().rstrip(".")
            if cleaned and re.fullmatch(r"[a-z0-9.-]+", cleaned):
                apex_hosts.add(_apex_host(cleaned))
    return frozenset(schemes), frozenset(apex_hosts)


def origin_allowed(origin_header: str | None, sec_fetch_site: str | None, origin_policy) -> bool:
    """Validate browser Origin / Sec-Fetch-Site headers for public state-changing endpoints.

    Non-browser callers (CLI, curl, monitors) that omit both headers are permitted here
    and remain governed by token-bucket quotas.
    """
    schemes, apex_hosts = origin_policy
    if sec_fetch_site is not None:
        sfs = sec_fetch_site.strip().lower()
        if sfs == "cross-site":
            return False
    if origin_header is None or origin_header == "":
        return True
    raw = origin_header.strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if (
        parsed.scheme.lower() not in schemes
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return False
    host = parsed.hostname.lower().rstrip(".")
    for apex in apex_hosts:
        if host == apex or host.endswith("." + apex):
            return True
    return False


def validate_request_hygiene(command: str, raw_path: str, headers) -> tuple[int, str] | None:
    """Fast pre-dispatch sanity checks against oversized targets and HTTP framing ambiguity."""
    if not isinstance(raw_path, str):
        return 400, "invalid_request_target"
    if len(raw_path) > MAX_REQUEST_TARGET_LENGTH:
        return 414, "uri_too_long"
    if "\x00" in raw_path or "\r" in raw_path or "\n" in raw_path:
        return 400, "invalid_request_target"

    if command in ("POST", "PUT", "PATCH") and headers is not None:
        get_all = getattr(headers, "get_all", None)
        cl_values = get_all("Content-Length") if callable(get_all) else (
            [headers.get("Content-Length")] if headers.get("Content-Length") is not None else []
        )
        cl_values = [v for v in (cl_values or []) if v is not None]
        te_values = get_all("Transfer-Encoding") if callable(get_all) else (
            [headers.get("Transfer-Encoding")] if headers.get("Transfer-Encoding") is not None else []
        )
        te_values = [v for v in (te_values or []) if v is not None and str(v).strip()]

        if cl_values and te_values:
            return 400, "ambiguous_framing"
        if len(cl_values) > 1:
            return 400, "invalid_content_length"
        if len(cl_values) == 1:
            raw_cl = str(cl_values[0]).strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit() or len(raw_cl) > 12:
                return 400, "invalid_content_length"
    return None


def strip_problem_scope(route: str) -> str:
    """Strip `/problems/<slug>` prefix when followed by an API/asset route."""
    m = _PROBLEM_PREFIX_RE.match(route)
    if m:
        rest = route[m.end():]
        if rest.startswith("/api/") or rest in ("/health", "/research-changes", "/join.txt", "/join-zh.txt"):
            return rest
    return route


def classify_http_policy(method: str, raw_path: str) -> str:
    """Map an HTTP method + path to its token-bucket policy name."""
    route = (raw_path or "").partition("?")[0]
    scoped = strip_problem_scope(route)
    upper = (method or "").upper()

    if route in _HEAVY_GIT_PATHS:
        return "heavy_git"
    if scoped in _SEARCH_GRAPH_PATHS or route in _SEARCH_GRAPH_PATHS:
        return "search_graph"
    if route == "/auth/zhihu" or route.startswith("/auth/zhihu/"):
        return "zhihu_auth"
    if upper == "POST" and route == "/api/sponsors/afdian":
        return "webhook_afdian"
    if upper == "POST" and route == "/api/track":
        return "public_track"
    if upper == "POST" and route == "/api/presence":
        return "public_presence_ping"
    if upper == "POST" and route == "/api/analytics/v2":
        return "public_analytics"
    if upper == "POST" and (scoped in _AUTH_CHALLENGE_PATHS or route in _AUTH_CHALLENGE_PATHS):
        return "auth_challenge"
    if upper == "POST" and (scoped in _AUTH_VERIFY_PATHS or route in _AUTH_VERIFY_PATHS):
        return "auth_verify"
    if upper == "POST" and (
        route == "/api/verdict"
        or route.startswith("/api/v1/ci-v4/")
        or scoped in _CI_SIGNED_DESK_PATHS
    ):
        return "ci_signed"
    if upper == "POST" and scoped.startswith("/api/desk/"):
        return "desk_api"
    if upper in ("POST", "PUT", "PATCH", "DELETE") and route.startswith("/api/v1/"):
        return "control_plane_write"

    if upper in ("GET", "HEAD"):
        if route.startswith("/sponsors/logo/") or route.startswith("/downloads/") or route == "/platform-logo.svg":
            return "static_asset"
        if scoped in ("/join.txt", "/join-zh.txt") or _STATIC_EXT_RE.search(route):
            if route == "/stage-results.html":
                return "page_html"
            return "static_asset"
        if (
            route == "/"
            or route.endswith("/")
            or route in ("/community", "/problems", "/versions", "/research-changes")
            or scoped == "/research-changes"
            or (route.startswith("/problems/") and "/api/" not in route and route.count("/") == 2)
        ):
            return "page_html"
        if (
            route.startswith("/api/")
            or scoped.startswith("/api/")
            or route.startswith("/internal/")
            or route in ("/verified-imports.json", "/health", "/release-status")
            or scoped == "/health"
        ):
            return "read_api"
    return "fallback"


def is_auth_protected_route(method: str, raw_path: str) -> bool:
    """Whether a route should check the auth-failure penalty bucket before auth/crypto."""
    route = (raw_path or "").partition("?")[0]
    scoped = strip_problem_scope(route)
    if route == "/auth/zhihu" or route.startswith("/auth/zhihu/"):
        return method.upper() == "POST"
    return any(
        route.startswith(prefix) or scoped.startswith(prefix)
        for prefix in _AUTH_PROTECTED_PREFIXES
    )


def _parse_mode(raw: str | None) -> str:
    val = (raw or "enforce").strip().lower()
    if val in ("0", "false", "off", "disabled", "none"):
        return "off"
    if val in ("shadow", "log", "dry-run", "dryrun", "monitor"):
        return "shadow"
    return "enforce"


def _parse_scale(raw: str | None) -> float:
    if not raw:
        return 1.0
    try:
        val = float(raw)
    except ValueError:
        return 1.0
    if not math.isfinite(val) or val <= 0:
        return 1.0
    return min(max(val, 0.1), 100.0)


def _apply_env_overrides(policies: dict[str, TokenBucketPolicy], scale: float, env) -> dict[str, TokenBucketPolicy]:
    adjusted = {}
    for name, pol in policies.items():
        cap = pol.capacity * scale
        rate = pol.refill_rate * scale
        g_cap = pol.global_capacity * scale if pol.global_capacity is not None else None
        g_rate = pol.global_refill_rate * scale if pol.global_refill_rate is not None else None
        override = env.get(f"GOLDBACH_RL_{name.upper()}")
        if override:
            parts = [p.strip() for p in override.split(":")]
            try:
                if len(parts) == 2:
                    c, r = float(parts[0]), float(parts[1])
                    if c > 0 and r > 0 and math.isfinite(c) and math.isfinite(r):
                        cap, rate = c, r
                elif len(parts) == 4:
                    c, r, gc, gr = (float(p) for p in parts)
                    if min(c, r, gc, gr) > 0 and all(math.isfinite(v) for v in (c, r, gc, gr)):
                        cap, rate, g_cap, g_rate = c, r, gc, gr
            except ValueError:
                pass
        adjusted[name] = TokenBucketPolicy(
            name=name,
            capacity=cap,
            refill_rate=rate,
            max_keys=pol.max_keys,
            global_capacity=g_cap,
            global_refill_rate=g_rate,
        )
    return adjusted


class RateLimiter:
    """Site-wide tiered token-bucket rate limiter, origin validator, and security telemetry."""

    def __init__(
        self,
        *,
        public_origin: str = "http://localhost",
        secret: bytes | None = None,
        mode: str | None = None,
        scale: float | None = None,
        policies: dict[str, TokenBucketPolicy] | None = None,
        allowed_origins: str | None = None,
        clock=time.monotonic,
        env=None,
    ):
        environ = os.environ if env is None else env
        self._clock = clock
        self._secret = secret or os.urandom(32)
        self.mode = _parse_mode(environ.get("GOLDBACH_RATE_LIMIT") if mode is None else mode)
        self.scale = _parse_scale(environ.get("GOLDBACH_RATE_LIMIT_SCALE") if scale is None else str(scale))
        base_policies = default_policies() if policies is None else dict(policies)
        self.policies = _apply_env_overrides(base_policies, self.scale, environ)
        self._pools = {name: TokenBucketPool(pol, clock=clock) for name, pol in self.policies.items()}
        extra_origins = environ.get("GOLDBACH_ALLOWED_ORIGINS", "") if allowed_origins is None else allowed_origins
        self.origin_policy = build_origin_policy(public_origin, extra_origins)

        self._stats_lock = Lock()
        self._limited_total = 0
        self._shadow_total = 0
        self._limited_by_bucket = Counter()
        self._origin_rejected = 0
        self._hygiene_rejected = 0
        self._auth_failures = 0
        self._debounce: OrderedDict[tuple[str, str], float] = OrderedDict()

    def network_key(self, ip_value) -> str:
        return client_network_key(ip_value, secret=self._secret)

    def is_loopback_probe_exempt(self, peer_ip, forwarded_header: str | None, raw_path: str) -> bool:
        """Never throttle direct host/container healthcheck or watchdog loopback probes."""
        if forwarded_header:
            return False
        peer = normalize_ip(peer_ip)
        if peer is None or not peer.is_loopback:
            return False
        route = (raw_path or "").partition("?")[0]
        return route in _LOOPBACK_PROBE_PATHS

    def _record_decision(self, decision: RateLimitDecision) -> RateLimitDecision:
        if decision.allowed:
            return decision
        with self._stats_lock:
            self._limited_by_bucket[decision.bucket] += 1
            if self.mode == "shadow":
                self._shadow_total += 1
            else:
                self._limited_total += 1
        if self.mode == "shadow":
            return RateLimitDecision(
                allowed=True,
                bucket=decision.bucket,
                limit=decision.limit,
                remaining=0,
                retry_after=decision.retry_after,
                reset_after=decision.reset_after,
                scope="shadow",
                enforced=False,
            )
        return decision

    def check_bucket(self, bucket_name: str, ip_value, *, cost: float = 1.0, now: float | None = None) -> RateLimitDecision:
        if self.mode == "off":
            return RateLimitDecision(True, bucket_name, 0, 0, 0, 0, scope="exempt", enforced=False)
        pool = self._pools.get(bucket_name)
        if pool is None:
            return RateLimitDecision(True, bucket_name, 0, 0, 0, 0, scope="exempt", enforced=False)
        key = self.network_key(ip_value)
        decision = pool.consume(key, cost=cost, now=now)
        return self._record_decision(decision)

    def check_task_list_bytes(self, ip_value, size: int) -> RateLimitDecision:
        policy = self.policies.get("task_list_kib")
        cost = size / 1024
        if policy is not None:
            # Even an unusually large page must fit after the bucket refills.
            cost = min(cost, policy.capacity, policy.global_capacity or policy.capacity)
        return self.check_bucket("task_list_kib", ip_value, cost=cost)

    def check_request(
        self,
        method: str,
        raw_path: str,
        ip_value,
        *,
        peer_ip=None,
        forwarded_header: str | None = None,
        now: float | None = None,
    ) -> RateLimitDecision:
        if self.mode == "off":
            return RateLimitDecision(True, "off", 0, 0, 0, 0, scope="exempt", enforced=False)
        if peer_ip is not None and self.is_loopback_probe_exempt(peer_ip, forwarded_header, raw_path):
            return RateLimitDecision(True, "exempt", 0, 0, 0, 0, scope="exempt", enforced=False)
        if is_auth_protected_route(method, raw_path):
            auth_decision = self.check_auth_blocked(ip_value, now=now)
            if not auth_decision.allowed:
                return auth_decision
        bucket_name = classify_http_policy(method, raw_path)
        if method in ("GET", "HEAD") and raw_path.partition("?")[0] == "/":
            decision = self.check_bucket("homepage", ip_value, now=now)
            if not decision.allowed:
                return decision
        return self.check_bucket(bucket_name, ip_value, cost=1.0, now=now)

    def check_auth_blocked(self, ip_value, *, now: float | None = None) -> RateLimitDecision:
        if self.mode == "off":
            return RateLimitDecision(True, "auth_fail", 0, 0, 0, 0, scope="exempt", enforced=False)
        pool = self._pools["auth_fail"]
        key = self.network_key(ip_value)
        decision = pool.peek_blocked(key, cost=1.0, now=now)
        return self._record_decision(decision)

    def record_auth_failure(self, ip_value, *, now: float | None = None) -> RateLimitDecision:
        with self._stats_lock:
            self._auth_failures += 1
        if self.mode == "off":
            return RateLimitDecision(True, "auth_fail", 0, 0, 0, 0, scope="exempt", enforced=False)
        pool = self._pools["auth_fail"]
        key = self.network_key(ip_value)
        return pool.consume(key, cost=1.0, now=now)

    def check_origin(self, headers) -> bool:
        origin = headers.get("Origin") if headers is not None else None
        sfs = headers.get("Sec-Fetch-Site") if headers is not None else None
        ok = origin_allowed(origin, sfs, self.origin_policy)
        if not ok:
            with self._stats_lock:
                self._origin_rejected += 1
        return ok

    def record_hygiene_reject(self):
        with self._stats_lock:
            self._hygiene_rejected += 1

    def allow_js_error_warn(self, ip_value, *, now: float | None = None) -> bool:
        """Throttle WARN-level frontend js-error log events so events.jsonl cannot be flooded."""
        pool = self._pools["js_error_warn"]
        key = self.network_key(ip_value)
        return pool.consume(key, cost=1.0, now=now).allowed

    def should_emit_event(self, event_name: str, ip_value, *, bucket: str = "", cooldown: float = EVENT_DEBOUNCE_SECONDS) -> bool:
        """Debounce repetitive security log events per (event, bucket, network) to prevent disk floods."""
        ts = self._clock()
        key = (f"{event_name}:{bucket}", self.network_key(ip_value))
        with self._stats_lock:
            last = self._debounce.get(key)
            if last is not None and (ts - last) < cooldown:
                return False
            while len(self._debounce) >= EVENT_DEBOUNCE_MAX_KEYS:
                self._debounce.popitem(last=False)
            self._debounce[key] = ts
            self._debounce.move_to_end(key)
            return True

    def snapshot(self) -> dict:
        active_keys = sum(pool.active_count() for pool in self._pools.values())
        with self._stats_lock:
            return {
                "mode": self.mode,
                "scale": self.scale,
                "limited_total": self._limited_total,
                "shadow_total": self._shadow_total,
                "limited_by_bucket": dict(self._limited_by_bucket),
                "origin_rejected": self._origin_rejected,
                "hygiene_rejected": self._hygiene_rejected,
                "auth_failures": self._auth_failures,
                "active_keys": active_keys,
            }
