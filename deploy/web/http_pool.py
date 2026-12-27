"""Keep-alive urllib handlers for outbound HTTP(S) API calls.

Stock ``urllib.request`` sends ``Connection: close`` and builds a fresh
``http.client`` connection for every request, so each call pays a new TCP/TLS
handshake (expensive for the GitHub device-flow polls and CI v4 log reads).
These handlers plug into ``urllib.request.build_opener`` and reuse idle
connections per destination.  Proxy handling (HTTP_PROXY / HTTPS_PROXY /
NO_PROXY) stays in urllib's ``ProxyHandler``: when it tunnels HTTPS through a
proxy, ``req._tunnel_host`` is preserved and the pooled connection performs the
same CONNECT tunnel as the default handler.

Only the standard library is used.  Connections are pooled per
(scheme, host, tunnel host, tunnel header digest, SSL context); stale idle
sockets are discarded and a reused connection that drops due to peer close
before a response is retried once with a fresh connection.
"""

from __future__ import annotations

import hashlib
import http.client
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

DEFAULT_IDLE_TTL_S = 25.0
DEFAULT_MAX_IDLE_PER_KEY = 6

_SSL_CONTEXT = None
_SSL_CONTEXT_LOCK = threading.Lock()

# Only errors that indicate an idle keep-alive socket was closed by the peer
# should trigger a transparent retry on a fresh connection. Never retry
# TimeoutError (which would double caller budgets and replay slow requests) or
# response-parsing HTTPExceptions.
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
    ssl.SSLEOFError,
)


def default_ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                ctx = ssl.create_default_context()
                try:
                    ctx.set_alpn_protocols(["http/1.1"])
                except NotImplementedError:
                    pass
                if getattr(ctx, "post_handshake_auth", None) is not None:
                    ctx.post_handshake_auth = True
                _SSL_CONTEXT = ctx
    return _SSL_CONTEXT


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _is_retryable_stale_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return False
    return isinstance(exc, _STALE_CONN_ERRORS)


def _is_replayable_body(data) -> bool:
    return data is None or isinstance(data, (bytes, bytearray, memoryview))


def _is_reusable_connection(conn, raw) -> bool:
    if raw.will_close:
        return False
    # On premature EOF with Content-Length > 0, HTTPResponse.read()/read1()
    # closes raw.fp (making isclosed() True) while leaving raw.length > 0 and
    # will_close False. Never return a truncated or disconnected socket to the pool.
    remaining = getattr(raw, "length", 0)
    if remaining not in (0, None):
        return False
    if getattr(raw, "chunked", False) and getattr(raw, "chunk_left", None) is not None:
        return False
    if isinstance(conn, http.client.HTTPConnection) and conn.sock is None:
        return False
    return True


class ConnectionPool:
    """Small bounded LIFO pool of idle ``http.client`` connections."""

    def __init__(self, *, idle_ttl: float = DEFAULT_IDLE_TTL_S, max_idle: int = DEFAULT_MAX_IDLE_PER_KEY,
                 clock=time.monotonic):
        self._lock = threading.Lock()
        self._idle: dict[tuple, list[tuple[float, object]]] = {}
        self._idle_ttl = float(idle_ttl)
        self._max_idle = int(max_idle)
        self._clock = clock

    def _pop_expired_locked(self, key: tuple, now: float) -> list[object]:
        bucket = self._idle.get(key)
        if not bucket:
            return []
        stale: list[object] = []
        fresh: list[tuple[float, object]] = []
        for stamp, candidate in bucket:
            if now - stamp <= self._idle_ttl:
                fresh.append((stamp, candidate))
            else:
                stale.append(candidate)
        if fresh:
            self._idle[key] = fresh
        else:
            self._idle.pop(key, None)
        return stale

    def acquire(self, key: tuple, factory):
        """Return ``(connection, reused)``; callers own the connection."""
        now = self._clock()
        conn = None
        reused = False
        with self._lock:
            stale = self._pop_expired_locked(key, now)
            bucket = self._idle.get(key)
            if bucket:
                _, conn = bucket.pop()
                reused = True
                if not bucket:
                    self._idle.pop(key, None)
        for old in stale:
            _close_quietly(old)
        if conn is None:
            conn = factory()
        return conn, reused

    def release(self, key: tuple, conn) -> None:
        now = self._clock()
        stored = False
        with self._lock:
            stale = self._pop_expired_locked(key, now)
            if self._max_idle > 0:
                bucket = self._idle.setdefault(key, [])
                if len(bucket) < self._max_idle:
                    bucket.append((now, conn))
                    stored = True
        for old in stale:
            _close_quietly(old)
        if not stored:
            _close_quietly(conn)

    def discard(self, conn) -> None:
        _close_quietly(conn)

    def idle_count(self, key: tuple | None = None) -> int:
        with self._lock:
            if key is not None:
                return len(self._idle.get(key, ()))
            return sum(len(bucket) for bucket in self._idle.values())

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for _, conn in bucket:
                _close_quietly(conn)


_DEFAULT_POOL = ConnectionPool()


def default_pool() -> ConnectionPool:
    return _DEFAULT_POOL


class _PooledResponse:
    """Wrap an ``HTTPResponse`` and hand its connection back when fully read."""

    def __init__(self, pool: ConnectionPool, key: tuple, conn, raw, url: str):
        self._pool = pool
        self._key = key
        self._conn = conn
        self._raw = raw
        self._finished = False
        self.url = url
        self.status = raw.status
        self.code = raw.status
        self.reason = raw.reason
        # urllib's error processor reads ``response.msg`` as the reason phrase
        # and ``response.info()`` for headers (see AbstractHTTPHandler.do_open).
        self.msg = raw.reason
        self.headers = raw.headers if hasattr(raw, "headers") else raw.msg

    def info(self):
        return self.headers

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.status

    def _close_raw_quietly(self) -> None:
        try:
            self._raw.close()
        except Exception:
            pass

    def _maybe_release(self) -> None:
        if self._finished:
            return
        raw = self._raw
        if raw.isclosed():
            self._finished = True
            if _is_reusable_connection(self._conn, raw):
                self._pool.release(self._key, self._conn)
            else:
                self._pool.discard(self._conn)

    def _abort(self) -> None:
        if not self._finished:
            self._finished = True
            self._pool.discard(self._conn)
        self._close_raw_quietly()

    def read(self, amt=None):
        try:
            data = self._raw.read(amt)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return data

    def read1(self, n=-1):
        try:
            data = self._raw.read1(n)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return data

    def readline(self, *args, **kwargs):
        try:
            data = self._raw.readline(*args, **kwargs)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return data

    def readinto(self, b):
        try:
            n = self._raw.readinto(b)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return n

    def readinto1(self, b):
        try:
            n = self._raw.readinto1(b)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return n

    def readlines(self, hint=-1):
        try:
            lines = self._raw.readlines(hint)
        except BaseException:
            self._abort()
            raise
        self._maybe_release()
        return lines

    def close(self) -> None:
        if not self._finished:
            if self._raw.isclosed():
                self._maybe_release()
                self._close_raw_quietly()
            else:
                self._abort()
        else:
            # HTTPResponse._close_conn() clears raw.fp without marking raw.closed
            # True; close raw here so callers observing resp.closed see True
            # without touching the already-released pooled socket.
            self._close_raw_quietly()

    @property
    def closed(self) -> bool:
        return self._raw.closed

    def isclosed(self) -> bool:
        return self._raw.isclosed()

    @property
    def will_close(self) -> bool:
        return self._raw.will_close

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def __getattr__(self, name):
        return getattr(self._raw, name)


def _pooled_open(handler, req):
    host = req.host
    if not host:
        raise urllib.error.URLError("no host given")
    headers = dict(req.unredirected_hdrs)
    headers.update({k: v for k, v in req.headers.items() if k not in headers})
    # Let the connection reuse its HTTP/1.1 keep-alive socket instead of the
    # default urllib "Connection: close".
    headers = {name.title(): val for name, val in headers.items() if name.lower() != "connection"}
    tunnel_host = getattr(req, "_tunnel_host", None)
    tunnel_headers = None
    if tunnel_host:
        tunnel_headers = {}
        for name in list(headers):
            if name.lower() == "proxy-authorization":
                tunnel_headers["Proxy-Authorization"] = headers.pop(name)
    tunnel_digest = ""
    if tunnel_headers:
        canonical = "\n".join(f"{k}:{v}" for k, v in sorted(tunnel_headers.items()))
        tunnel_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    key = (
        handler._scheme,
        host,
        tunnel_host or "",
        tunnel_digest,
        getattr(handler, "_context", None),
    )
    raw_timeout = getattr(req, "timeout", None)
    if raw_timeout is None or raw_timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        timeout = socket.getdefaulttimeout()
    else:
        timeout = raw_timeout
    debuglevel = getattr(handler, "_debuglevel", 0)

    def factory():
        conn = handler._new_connection(host, timeout)
        if debuglevel:
            conn.set_debuglevel(debuglevel)
        if tunnel_host:
            conn.set_tunnel(tunnel_host, headers=tunnel_headers)
        return conn

    pool = handler._pool
    raw = None
    conn = None
    can_retry_body = _is_replayable_body(req.data)
    for attempt in range(2):
        if attempt == 0:
            conn, reused = pool.acquire(key, factory)
        else:
            # Always retry stale keep-alive errors on a genuinely fresh connection
            # rather than popping another stale idle socket from the pool.
            conn, reused = factory(), False
        request_phase = True
        try:
            conn.timeout = timeout
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.settimeout(timeout)
            conn.request(
                req.get_method(),
                req.selector,
                req.data,
                headers,
                encode_chunked=req.has_header("Transfer-encoding"),
            )
            request_phase = False
            raw = conn.getresponse()
            break
        except BaseException as exc:
            pool.discard(conn)
            conn = None
            # A pooled connection may have been closed by the peer while idle;
            # retry once on a fresh connection only for peer-close errors and
            # replayable request bodies.
            if reused and attempt == 0 and can_retry_body and _is_retryable_stale_error(exc):
                continue
            if request_phase and isinstance(exc, OSError) and not isinstance(exc, urllib.error.URLError):
                raise urllib.error.URLError(exc) from exc
            raise
    if raw is None:  # pragma: no cover - defensive
        raise urllib.error.URLError("no response received")
    return _PooledResponse(pool, key, conn, raw, req.get_full_url())


class PooledHTTPHandler(urllib.request.HTTPHandler):
    """``HTTPHandler`` that reuses idle plain-HTTP connections."""

    _scheme = "http"

    def __init__(self, debuglevel=None, pool: ConnectionPool | None = None):
        super().__init__(debuglevel if debuglevel is not None else 0)
        self._pool = pool if pool is not None else _DEFAULT_POOL

    def _new_connection(self, host, timeout):
        return http.client.HTTPConnection(host, timeout=timeout)

    def http_open(self, req):
        return _pooled_open(self, req)


class PooledHTTPSHandler(urllib.request.HTTPSHandler):
    """``HTTPSHandler`` that reuses idle TLS connections."""

    _scheme = "https"

    def __init__(self, debuglevel=None, context=None, pool: ConnectionPool | None = None):
        super().__init__(
            debuglevel=debuglevel if debuglevel is not None else 0,
            context=context or default_ssl_context(),
        )
        self._pool = pool if pool is not None else _DEFAULT_POOL

    def _new_connection(self, host, timeout):
        return http.client.HTTPSConnection(host, timeout=timeout, context=self._context)

    def https_open(self, req):
        return _pooled_open(self, req)
