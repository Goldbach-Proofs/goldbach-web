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

from collections import Counter
from threading import Lock
import time


def classify_route_group(route):
    if not route:
        return "other"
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
    if route.endswith("/api/overview") or route == "/api/overview":
        return "overview"
    if route.rstrip("/") == "/api/v1/tasks":
        return "v1_tasks"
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


class Metrics:
    """In-memory request counters exposed by GET /api/metrics. No I/O on the hot path."""

    SELF_PATH = "/api/metrics"
    METHODS = ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS")
    ENDPOINTS = ("/api/presence", "/api/track", "/health")
    ROUTE_GROUPS = (
        "html", "overview", "tasks", "task_detail", "desk_write",
        "verdict", "graph", "ops", "internal", "platform", "static", "v1_tasks", "other",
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
        self._started_wall = time.time()
        self._started_mono = time.monotonic()
        self._total = 0
        self._self = 0
        self._failed = 0
        self._sqlite_errors = 0
        self._by_status = Counter()
        self._by_class = Counter(dict.fromkeys(self.CLASSES, 0))
        self._by_method = Counter(dict.fromkeys(self.METHODS + ("OTHER",), 0))
        self._by_endpoint = Counter(dict.fromkeys(self.ENDPOINTS + ("other",), 0))
        self._by_route_group = Counter(dict.fromkeys(self.ROUTE_GROUPS, 0))
        self._latency_buckets = Counter(dict.fromkeys([label for label, _ in self.LATENCY_BOUNDS] + [">1000"], 0))
        self._latency_count = 0
        self._latency_sum_ms = 0.0
        self._task_lists = Counter(dict.fromkeys(("responses", "body_bytes", "summary", "gzip", "not_modified"), 0))

    def record_task_list(self, size, *, summary, compressed=False, not_modified=False):
        """Successful GETs only. Count bytes after encoding, without any client or task labels."""
        with self._lock:
            self._task_lists["responses"] += 1
            self._task_lists["body_bytes"] += size
            self._task_lists["summary"] += int(summary)
            self._task_lists["gzip"] += int(compressed)
            self._task_lists["not_modified"] += int(not_modified)

    def record_sqlite_error(self):
        with self._lock:
            self._sqlite_errors += 1

    def record(self, method, path, code, latency_ms=None):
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
            if isinstance(latency_ms, (int, float)) and latency_ms >= 0:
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
                if bucket is not None:
                    self._latency_buckets[bucket] += 1
                    self._latency_count += 1
                    self._latency_sum_ms += lat_val
        except Exception:
            # Never let metrics break a response, but surface the loss instead of hiding it.
            try:
                with self._lock:
                    self._failed += 1
            except Exception:
                pass

    def snapshot(self, cache_stats=None):
        with self._lock:
            total, self_requests, failed = self._total, self._self, self._failed
            sqlite_errors = self._sqlite_errors
            by_status, by_class = dict(self._by_status), dict(self._by_class)
            by_method, by_endpoint = dict(self._by_method), dict(self._by_endpoint)
            by_route_group = dict(self._by_route_group)
            task_lists = dict(self._task_lists)
            lat_buckets = dict(self._latency_buckets)
            lat_count, lat_sum = self._latency_count, round(self._latency_sum_ms, 2)
        payload = {
            "started_at": self._started_wall,
            "uptime_seconds": time.monotonic() - self._started_mono,
            "requests": {
                "total": total,
                "by_status": by_status,
                "by_class": by_class,
                "by_method": by_method,
                "by_endpoint": by_endpoint,
                "by_route_group": by_route_group,
            },
            "latency_ms": {
                "count": lat_count,
                "sum_ms": lat_sum,
                "avg_ms": round(lat_sum / lat_count, 2) if lat_count else 0.0,
                "buckets": lat_buckets,
            },
            "errors": {
                "total": by_class["4xx"] + by_class["5xx"],
                "client": by_class["4xx"],
                "server": by_class["5xx"],
            },
            "db": {"sqlite_errors": sqlite_errors},
            "v1_task_lists": task_lists,
            "excluded": {"self": self_requests, "failed": failed},
        }
        if cache_stats is not None:
            payload["cache"] = cache_stats
        return payload
