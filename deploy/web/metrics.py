"""内存级 HTTP 指标、路由分组、延迟分桶与缓存/库健康统计（metrics.py）。

【设计意图】
在热路径零磁盘 I/O 的前提下，为 `/api/metrics` 提供比单纯状态码更细颗粒度的可观测视图，
既严格保持既有 `by_endpoint`（`/api/presence`、`/api/track`、`/health`、`other`）向后兼容，
又新增按业务路由分组（含预留的 `ops` 客服网关组）、固定 5 档延迟直方图桶、缓存命中率与 SQLite 异常计数。

【核心实现】
- `classify_route_group(route)`：将路径归一化为 `html` / `overview` / `tasks` / `task_detail` / `desk_write` / `verdict` / `graph` / `ops` / `static` / `other`。
- `Metrics.record(method, path, code, latency_ms=None)` 与 `Metrics.record_sqlite_error()`。
- `Metrics.snapshot(cache_stats=None)`：输出完整 JSON 快照供看门狗与监控面板消费。
"""

from collections import Counter, deque
from dataclasses import dataclass
from math import isfinite
from threading import Lock
import time


def read_body_chunk(handler, size):
    """Count only time spent inside stream reads, including a failed or partial read."""
    elapsed = getattr(handler, "_body_read_s", None)
    if not isinstance(elapsed, (int, float)):
        return handler.rfile.read(size)
    active = getattr(handler, "_active_request", None)
    if active is not None:
        active.phase("body")
    start = time.monotonic()
    try:
        return handler.rfile.read(size)
    finally:
        handler._body_read_s = elapsed + (time.monotonic() - start)
        if active is not None:
            active.phase("handler")


def classify_route_group(route):
    if not route:
        return "other"
    if route.startswith("/api/v1/"):
        if route.startswith("/api/v1/console/"):
            return "console"
        if route in ("/api/v1/ci-v4/events", "/api/v1/ci-v4/archived", "/api/v1/ci-v4/batch"):
            return "ci_callback"
        return "control_plane"
    if route.startswith("/internal/ops"):
        return "ops"
    if route.startswith("/internal/"):
        return "internal"
    if route.startswith("/api/graph/"):
        return "graph"
    if route == "/api/verdict":
        return "verdict"
    if "/api/desk/" in route:
        return "desk_write"
    if route.endswith("/api/overview"):
        return "overview"
    if route == "/api/atlas":
        return "atlas"
    if route == "/api/atlas-delta":
        return "atlas_delta"
    if route.endswith(("/api/tasks", "/api/task-page", "/api/task-search")):
        return "tasks"
    if route.endswith("/api/task"):
        return "task_detail"
    if route in ("/api/presence", "/api/track", "/health", "/api/tools", "/api/skills"):
        return "platform"
    if route == "/" or route.endswith("/") or route.endswith((".html", "/research-changes")):
        return "html"
    if route.endswith((".js", ".css", ".svg", ".png", ".ico", ".txt", ".json")):
        return "static"
    return "other"


def _latency_summary(buckets, elapsed_ms):
    count = sum(buckets.values())
    return {
        "count": count,
        "sum_ms": round(elapsed_ms, 2),
        "avg_ms": round(elapsed_ms / count, 2) if count else 0.0,
        "buckets": buckets,
    }


class _ActiveRequest:
    """One writer per request. Publish route and phase as one immutable pair."""

    __slots__ = ("started", "state")

    def __init__(self, started):
        self.started = started
        self.state = ("unparsed", "headers")

    def parsed(self, method, path):
        route = path.partition("?")[0]
        group = None if route == Metrics.SELF_PATH and method in ("GET", "HEAD") else classify_route_group(route)
        self.state = (group, "handler")

    def phase(self, name):
        self.state = (self.state[0], name)


def _inflight_summary(requests, now):
    # Instantaneous gauges, independent of counters recorded at send_response.
    rows = {}
    for started, (group, phase) in requests:
        if group is None:
            continue
        age = max(0, now - started)
        if group not in rows:
            rows[group] = dict(count=0, headers=0, body=0, handler=0, response=0,
                               over_1s=0, over_10s=0, over_60s=0, oldest_ms=0)
        row = rows[group]
        row["count"] += 1
        row[phase] += 1
        row["over_1s"] += age > 1
        row["over_10s"] += age > 10
        row["over_60s"] += age > 60
        row["oldest_ms"] = max(row["oldest_ms"], round(age * 1000, 2))
    return rows


@dataclass(slots=True)
class _RouteSample:
    requests: int = 0
    client_errors: int = 0
    limited: int = 0
    failed: int = 0
    slow: int = 0

    def add(self, other):
        self.requests += other.requests
        self.client_errors += other.client_errors
        self.limited += other.limited
        self.failed += other.failed
        self.slow += other.slow

    def summary(self, seconds):
        return dict(requests=self.requests, client_errors=self.client_errors,
                    limited=self.limited, failed=self.failed, slow=self.slow,
                    qps=round(self.requests / seconds, 3) if seconds else None)


class Metrics:
    """In-memory request counters exposed by GET /api/metrics. No I/O on the hot path."""

    SELF_PATH = "/api/metrics"
    WINDOW = 300
    METHODS = ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS")
    ENDPOINTS = ("/api/presence", "/api/track", "/health")
    ROUTE_GROUPS = (
        "html", "overview", "atlas", "atlas_delta", "tasks", "task_detail", "desk_write",
        "verdict", "graph", "ops", "internal", "platform", "static", "other",
        "control_plane", "console", "ci_callback",
    )
    LATENCY_BOUNDS = (
        ("<=10", 10.0),
        ("<=50", 50.0),
        ("<=200", 200.0),
        ("<=1000", 1000.0),
    )
    CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx", "other")

    def __init__(self):
        self._lock = Lock()
        self._active = set()
        self._started_wall = time.time()
        # Bind the bucket clock once, independently of request-body timing.
        self._window_clock = time.monotonic
        self._started_mono = self._window_clock()
        # One mutable second plus five minutes of closed buckets. Keys are
        # restricted to ROUTE_GROUPS, independent of request volume.
        self._seconds = deque(maxlen=self.WINDOW + 1)
        self._total = 0
        self._self = 0
        self._failed = 0
        self._sqlite_errors = 0
        self._by_status = Counter()
        self._by_class = dict.fromkeys(self.CLASSES, 0)
        self._by_method = dict.fromkeys(self.METHODS + ("OTHER",), 0)
        self._by_endpoint = dict.fromkeys(self.ENDPOINTS + ("other",), 0)
        self._by_route_group = dict.fromkeys(self.ROUTE_GROUPS, 0)
        self._route_errors = {g: dict.fromkeys(("4xx", "429", "5xx"), 0) for g in self.ROUTE_GROUPS}
        # Never index by URLs, query parameters, IDs or handles. Derive global
        # totals on scrape and preserve the original five disjoint buckets.
        self._labels = tuple(label for label, _ in self.LATENCY_BOUNDS) + (">1000",)
        self._buckets = {g: dict.fromkeys(self._labels, 0) for g in self.ROUTE_GROUPS}
        self._elapsed = dict.fromkeys(self.ROUTE_GROUPS, 0.0)
        self._slow = {g: dict(sum_ms=0.0, over_10s=0, over_60s=0, timed=0,
                              headers_ms=0.0, body_ms=0.0, handler_ms=0.0)
                      for g in self.ROUTE_GROUPS}

    def begin_request(self, started):
        # Never retain the handler, stream, headers, request ID or raw URL.
        request = _ActiveRequest(started)
        with self._lock:
            self._active.add(request)
        return request

    def end_request(self, request):
        with self._lock:
            self._active.discard(request)

    def record_sqlite_error(self):
        with self._lock:
            self._sqlite_errors += 1

    def record(self, method, path, code, latency_ms=None, *, headers_ms=None, body_ms=0):
        try:
            route = path.partition("?")[0] if isinstance(path, str) else ""
            # Only reads of the endpoint are excluded; a rejected method still counts as an error.
            if route == self.SELF_PATH and method in ("GET", "HEAD"):
                with self._lock:
                    self._self += 1
                return
            if isinstance(code, str) and code.isascii() and code.isdigit():
                code = int(code)
            if isinstance(code, int) and 100 <= code <= 599:
                # int() first: str(HTTPStatus.NOT_IMPLEMENTED) is the enum name before 3.11.
                status, klass = str(int(code)), f"{code // 100}xx"
            else:
                status, klass = "unknown", "other"
            name = method if method in self.METHODS else "OTHER"
            endpoint = route if route in self.ENDPOINTS else "other"
            group = classify_route_group(route)
            bucket = None
            lat_val = None
            if isinstance(latency_ms, (int, float)) and latency_ms >= 0 and isfinite(latency_ms):
                lat_val = float(latency_ms)
                bucket = ">1000"
                for label, bound in self.LATENCY_BOUNDS:
                    if lat_val <= bound:
                        bucket = label
                        break
            with self._lock:
                self._total += 1
                self._by_status[status] += 1
                self._by_class[klass] += 1
                self._by_method[name] += 1
                self._by_endpoint[endpoint] += 1
                self._by_route_group[group] += 1
                if klass in ("4xx", "5xx"):
                    self._route_errors[group][klass] += 1
                    if status == "429":
                        self._route_errors[group]["429"] += 1
                if bucket is not None:
                    self._buckets[group][bucket] += 1
                    self._elapsed[group] += lat_val
                    if bucket == ">1000":
                        slow = self._slow[group]
                        slow["sum_ms"] += lat_val
                        slow["over_10s"] += lat_val > 10_000
                        slow["over_60s"] += lat_val > 60_000
                        # An early parse error has no complete timing breakdown.
                        if (isinstance(headers_ms, (int, float)) and 0 <= headers_ms <= lat_val
                                and isinstance(body_ms, (int, float)) and 0 <= body_ms <= lat_val - headers_ms):
                            slow["timed"] += 1
                            slow["headers_ms"] += headers_ms
                            slow["body_ms"] += body_ms
                            slow["handler_ms"] += lat_val - headers_ms - body_ms
                if not (method in ("GET", "HEAD") and route.startswith("/api/v1/console/operations/")):
                    self._record_second(group, klass, status, bucket)
        except Exception:
            # Never let metrics break a response, but surface the loss instead of hiding it.
            try:
                with self._lock:
                    self._failed += 1
            except Exception:
                pass

    def _record_second(self, group, klass, status, bucket):
        """Called under the metric lock after all cumulative counters are complete."""
        second = int(self._window_clock() - self._started_mono)
        if not self._seconds or self._seconds[-1][0] != second:
            self._seconds.append((second, {}))
        routes = self._seconds[-1][1]
        if group not in routes:
            routes[group] = _RouteSample()
        sample = routes[group]
        sample.requests += 1
        sample.client_errors += klass == "4xx"
        sample.limited += status == "429"
        sample.failed += klass == "5xx"
        sample.slow += bucket == ">1000"

    def request_window(self):
        """Completed seconds since startup. Idle time counts, pre-start time does not."""
        with self._lock:
            end = int(self._window_clock() - self._started_mono)
            start = max(0, end - self.WINDOW)
            # Writers only mutate the current second. Aggregate closed seconds
            # outside the request lock, even when every route has traffic.
            buckets = {stamp: rows for stamp, rows in self._seconds if start <= stamp < end}
        recent = min(60, end)
        totals = _RouteSample()
        groups = {}
        series = []
        for stamp in range(start, end):
            row = _RouteSample()
            for name, sample in buckets.get(stamp, {}).items():
                row.add(sample)
                if stamp >= end - recent:
                    if name not in groups:
                        groups[name] = _RouteSample()
                    groups[name].add(sample)
            series.append(dict(requests=row.requests, failed=row.failed, limited=row.limited, slow=row.slow))
            if stamp >= end - recent:
                totals.add(row)
        last = series[-10:]
        return {
            "seconds": recent, "series": series, "recent": totals.summary(recent),
            "qps_10s": round(sum(s["requests"] for s in last) / len(last), 3) if last else None,
            "peak_qps": max((s["requests"] for s in series), default=None),
            "routes": [{"group": name, **row.summary(recent)}
                       for name, row in sorted(groups.items(), key=lambda x: (-x[1].requests, x[0]))],
        }

    def snapshot(self, cache_stats=None):
        with self._lock:
            active = [(request.started, request.state) for request in self._active]
            now = time.monotonic()
            total, self_requests, failed = self._total, self._self, self._failed
            sqlite_errors = self._sqlite_errors
            by_status, by_class = dict(self._by_status), dict(self._by_class)
            by_method, by_endpoint = dict(self._by_method), dict(self._by_endpoint)
            by_route_group = dict(self._by_route_group)
            buckets = {g: row.copy() for g, row in self._buckets.items() if by_route_group[g]}
            route_errors = {g: self._route_errors[g].copy() for g in buckets}
            elapsed = self._elapsed.copy()
            slow = {g: self._slow[g].copy() for g, row in buckets.items() if row[">1000"]}
        total_buckets = {k: sum(row[k] for row in buckets.values()) for k in self._labels}
        latency = _latency_summary(total_buckets, sum(elapsed.values()))
        latency["by_route_group"] = {
            group: _latency_summary(row, elapsed[group]) for group, row in buckets.items()
        }
        for group, values in slow.items():
            latency["by_route_group"][group]["slow"] = {k: round(v, 2) for k, v in values.items()}
        payload = {
            "started_at": self._started_wall,
            "uptime_seconds": now - self._started_mono,
            "inflight": _inflight_summary(active, now),
            "requests": {
                "total": total,
                "by_status": by_status,
                "by_class": by_class,
                "by_method": by_method,
                "by_endpoint": by_endpoint,
                "by_route_group": by_route_group,
                "errors_by_route_group": route_errors,
            },
            "latency_ms": latency,
            "errors": {
                "total": by_class["4xx"] + by_class["5xx"],
                "client": by_class["4xx"],
                "server": by_class["5xx"],
            },
            "db": {"sqlite_errors": sqlite_errors},
            "excluded": {"self": self_requests, "failed": failed},
        }
        if cache_stats is not None:
            payload["cache"] = cache_stats
        return payload
