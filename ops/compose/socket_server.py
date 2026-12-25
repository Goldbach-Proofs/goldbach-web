"""Serve a release to the host reverse proxy over its slot's Unix socket."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import os
from pathlib import Path
import signal
import socket
import socketserver
import sys
from threading import Lock, Thread, local
from time import monotonic_ns
from uuid import uuid4
sys.path.insert(0, "/app/ops")
from runtime import request_handler

_OVERLOAD_BODY = b'{"error":"server_overloaded"}'
_OVERLOAD_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json; charset=utf-8\r\n"
    b"Cache-Control: no-store\r\n"
    b"X-Content-Type-Options: nosniff\r\n"
    b"Retry-After: 2\r\n"
    b"Connection: close\r\n"
    + f"Content-Length: {len(_OVERLOAD_BODY)}\r\n\r\n".encode("ascii")
    + _OVERLOAD_BODY
)


class Gateway(socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True, *, max_workers=None, max_queued=None):
        workers = max_workers or int(os.getenv("GOLDBACH_MAX_WORKERS", "64"))
        if max_queued is None:
            raw_queued = os.getenv("GOLDBACH_MAX_QUEUED")
            queued = int(raw_queued) if raw_queued is not None else max(64, workers * 4)
        else:
            queued = int(max_queued)
        if queued < 0:
            raise ValueError("max_queued must be >= 0")
        self.route_active = None
        self.connection = local()
        self._workers, self._max_queued = workers, queued
        self._gate = Lock()
        self._opened_ns = self._accounted_ns = monotonic_ns()
        self._busy_ns = self._pending_ns = self._saturated_ns = 0
        self._pending = self._busy = self._started = 0
        self._rejected = self._cancelled = 0
        self._wait_ns = self._longest_ns = self._over_1s = 0
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="http-worker")
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def _reject_overloaded(self, request):
        try:
            request.settimeout(1.0)
            request.sendall(_OVERLOAD_RESPONSE)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def _account_occupancy(self):
        """Under _gate, account for the previous counts up to this transition or scrape."""
        now = monotonic_ns()
        elapsed = now - self._accounted_ns
        self._accounted_ns = now
        self._busy_ns += elapsed * self._busy
        # Include route checks and unfinished or cancelled waits. wait_ms only
        # counts a connection's full wait once a worker actually starts it.
        self._pending_ns += elapsed * self._pending
        if self._busy == self._workers:
            self._saturated_ns += elapsed
        return now

    def gateway_stats(self):
        """Connection counters live for the slot's socket lifetime, across writer changes."""
        with self._gate:
            now = self._account_occupancy()
            return {
                "uptime_seconds": (now - self._opened_ns) / 1_000_000_000,
                "busy_ms": round(self._busy_ns / 1_000_000, 2),
                "pending_ms": round(self._pending_ns / 1_000_000, 2),
                "saturated_ms": round(self._saturated_ns / 1_000_000, 2),
                "workers": self._workers, "max_queued": self._max_queued,
                "pending": self._pending, "busy": self._busy, "started": self._started,
                "rejected": self._rejected, "cancelled": self._cancelled,
                "wait_ms": round(self._wait_ns / 1_000_000, 2),
                "max_wait_ms": round(self._longest_ns / 1_000_000, 2), "over_1s": self._over_1s,
            }

    def process_request(self, request, client_address):
        # Reserve capacity and update counters together. Keep filesystem and
        # socket I/O and executor calls outside this lock.
        with self._gate:
            full = self._pending + self._busy >= self._workers + self._max_queued
            if full:
                self._rejected += 1
            else:
                queued_at = self._account_occupancy()
                self._pending += 1
        if full:
            self._reject_overloaded(request)
            return
        try:
            arrived_active = self.route_active is not None and self.route_active()
            future = self._pool.submit(self.process_request_thread, request, client_address, arrived_active, queued_at)
        except BaseException:
            with self._gate:
                self._account_occupancy()
                self._pending -= 1
            self.shutdown_request(request)
            raise
        future.add_done_callback(lambda done: self._close_cancelled(done, request))

    def _close_cancelled(self, future, request):
        # shutdown(cancel_futures=True) skips the worker's finally block.
        if future.cancelled():
            with self._gate:
                self._account_occupancy()
                self._pending -= 1
                self._cancelled += 1
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address, arrived_active, queued_at):
        with self._gate:
            wait = self._account_occupancy() - queued_at
            self._pending -= 1
            self._busy += 1
            self._started += 1
            self._wait_ns += wait
            self._longest_ns = max(self._longest_ns, wait)
            self._over_1s += wait > 1_000_000_000
        try:
            self.connection.arrived_active = arrived_active
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            with self._gate:
                self._account_occupancy()
                self._busy -= 1
            self.shutdown_request(request)

    def server_close(self):
        super().server_close()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def get_request(self):
        conn, _ = super().get_request()
        conn.settimeout(30)
        return conn, ("127.0.0.1", 0)

    def finish_request(self, request, address):
        request_handler()(request, address, self)

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def connect_to(path):
    conn = HTTPConnection("localhost", timeout=5)
    conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.sock.settimeout(5)
    try:
        conn.sock.connect(str(path))
    except OSError:
        conn.close()
        raise
    return conn


def _socket_mode():
    raw = os.getenv("GOLDBACH_SOCKET_MODE", "").strip()
    if not raw:
        return 0o666
    try:
        mode = int(raw, 8)
    except ValueError as exc:
        raise ValueError(f"Invalid GOLDBACH_SOCKET_MODE: {raw!r}") from exc
    if mode not in (0o600, 0o660, 0o666):
        raise ValueError(f"GOLDBACH_SOCKET_MODE must be one of 0600, 0660, or 0666: {raw!r}")
    return mode


def serve_slot(path, *, active_socket=Path('/routing/active.sock'), stopping=lambda: False):
    socket_mode = _socket_mode()
    candidate = path.with_name(f".site-{uuid4().hex}.sock")
    route_fd = None
    try:
        with Gateway(str(candidate), None) as server:
            if os.getenv("WEB_ENV") in ("staging", "production"):
                import runtime
                from phase1_writer import owns_socket

                own_socket = candidate.stat()
                runtime.phase1.is_active = lambda: owns_socket(active_socket, own_socket)
                runtime.phase1.scratch = path.parent
                runtime.phase1.route = active_socket
                server.route_active = runtime.phase1.is_active
            if (os.getenv("WEB_ENV") in ("staging", "production") and os.getenv("GOLDBACH_ANALYTICS_DSN")
                    and os.path.isdir("/routing")):
                import runtime

                route_fd = os.open(candidate, os.O_PATH | os.O_NOFOLLOW)
                runtime.analytics_route = ("/routing/active.sock", route_fd)
            request_handler()
            server.server_name = "localhost"
            server.server_port = 0
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                if os.getenv("WEB_ENV") == "production" and os.getenv("GOLDBACH_STATIC_CDN") == "1":
                    from frontend_probe import check_candidate
                    from web import static_release

                    sha = os.environ["SITE_SHA"]
                    check_candidate(lambda: connect_to(candidate), sha, stylesheet=static_release.expected_stylesheet(sha))
                if not stopping():
                    candidate.chmod(socket_mode)
                    candidate.replace(path)
                while not stopping() and worker.is_alive():
                    worker.join(timeout=0.2)
            finally:
                server.shutdown()
                worker.join()
    finally:
        if route_fd is not None:
            runtime.analytics_route = None
            os.close(route_fd)
            if runtime.current_app is not None:
                runtime.current_app.ANALYTICS.close(2)
        candidate.unlink(missing_ok=True)


def main():
    terminating = False

    def request_stop(_signum, _frame):
        nonlocal terminating
        terminating = True

    signal.signal(signal.SIGTERM, request_stop)
    serve_slot(Path("/socket/site.sock"), stopping=lambda: terminating)


if __name__ == "__main__":
    main()
