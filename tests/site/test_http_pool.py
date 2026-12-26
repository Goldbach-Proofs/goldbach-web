"""Offline tests for the keep-alive urllib handlers in deploy.web.http_pool."""

import http.client
import http.server
import json
import socket
import ssl
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from deploy import github_identity
from deploy.web import http_pool
from deploy.web.control_plane import ci_v4


class FakeRawResponse:
    def __init__(self, body=b'{"ok":true}', status=200, reason="OK", will_close=False):
        self.status = status
        self.reason = reason
        self.headers = {"Content-Type": "application/json"}
        self.will_close = will_close
        self._body = body
        self._pos = 0
        self._closed = False

    def read(self, amt=None):
        if amt is None:
            amt = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + amt]
        self._pos += len(chunk)
        if self._pos >= len(self._body):
            self._closed = True
        return chunk

    def read1(self, n=-1):
        return self.read(None if n is None or n < 0 else n)

    def readline(self, limit=-1):
        raise AssertionError("unexpected readline")

    def isclosed(self):
        return self._closed

    @property
    def closed(self):
        return self._closed

    def close(self):
        self._closed = True

    def info(self):
        return self.headers

    def getcode(self):
        return self.status


class FakeConnection:
    def __init__(self, handler, host, timeout):
        self.handler = handler
        self.host = host
        self.timeout = timeout
        self.sock = None
        self.requests = []
        self.tunnel = None
        self.debuglevel = 0
        self.closed = False
        self._pending = None

    def set_debuglevel(self, level):
        self.debuglevel = level

    def set_tunnel(self, host, headers=None):
        self.tunnel = (host, headers)

    def request(self, method, selector, data=None, headers=None, encode_chunked=False):
        self.requests.append(
            {"method": method, "selector": selector, "data": data, "headers": dict(headers or {})}
        )
        behavior = self.handler.behaviors.pop(0) if self.handler.behaviors else FakeRawResponse()
        if isinstance(behavior, tuple) and len(behavior) == 2 and behavior[0] == "getresponse_error":
            self._pending = behavior[1]
            return
        if isinstance(behavior, BaseException):
            raise behavior
        self._pending = behavior

    def getresponse(self):
        if isinstance(self._pending, BaseException):
            raise self._pending
        return self._pending

    def close(self):
        self.closed = True


class FakeHTTPSHandler(http_pool.PooledHTTPSHandler):
    def __init__(self, pool, *, context=None):
        super().__init__(context=context, pool=pool)
        self.created = []
        self.behaviors = []

    def _new_connection(self, host, timeout):
        conn = FakeConnection(self, host, timeout)
        self.created.append(conn)
        return conn


class ConnectionPoolTests(unittest.TestCase):
    def make(self):
        self.now = [100.0]
        self.pool = http_pool.ConnectionPool(idle_ttl=25.0, clock=lambda: self.now[0])
        self.handler = FakeHTTPSHandler(self.pool)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), self.handler)

    def open(self, url="https://api.example.test/user", amt=None):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with self.opener.open(req, timeout=5) as resp:
            return resp.status, resp.read(amt)

    def test_reuses_https_connection_and_keeps_host_header(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b'{"n":1}'), FakeRawResponse(b'{"n":2}')]
        self.assertEqual(self.open(), (200, b'{"n":1}'))
        self.assertEqual(self.open(), (200, b'{"n":2}'))
        self.assertEqual(len(self.handler.created), 1)
        conn = self.handler.created[0]
        self.assertEqual(len(conn.requests), 2)
        headers = {k.lower(): v for k, v in conn.requests[0]["headers"].items()}
        self.assertNotIn("connection", headers)
        self.assertEqual(headers.get("host"), "api.example.test")
        self.assertEqual(self.pool.idle_count(), 1)

    def test_reused_connection_dropped_by_peer_is_retried_once(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"first")]
        self.assertEqual(self.open()[1], b"first")
        self.handler.behaviors = [ConnectionResetError("peer closed"), FakeRawResponse(b"second")]
        self.assertEqual(self.open()[1], b"second")
        self.assertEqual(len(self.handler.created), 2)
        self.assertTrue(self.handler.created[0].closed)
        self.assertEqual(len(self.handler.created[1].requests), 1)

    def test_response_with_connection_close_is_not_pooled(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"one", will_close=True), FakeRawResponse(b"two")]
        self.assertEqual(self.open()[1], b"one")
        self.assertEqual(self.pool.idle_count(), 0)
        self.assertEqual(self.open()[1], b"two")
        self.assertEqual(len(self.handler.created), 2)

    def test_partially_read_response_is_discarded_on_close(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"abcdef"), FakeRawResponse(b"next")]
        self.assertEqual(self.open(amt=2)[1], b"ab")
        self.assertTrue(self.handler.created[0].closed)
        self.assertEqual(self.pool.idle_count(), 0)
        self.assertEqual(self.open()[1], b"next")
        self.assertEqual(len(self.handler.created), 2)

    def test_idle_connection_expires_after_ttl(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"a"), FakeRawResponse(b"b")]
        self.open()
        self.now[0] += 26.0
        self.open()
        self.assertEqual(len(self.handler.created), 2)
        self.assertTrue(self.handler.created[0].closed)

    def test_error_response_is_not_pooled_and_close_discards_connection(self):
        import urllib.error
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"missing", status=404, reason="Not Found")]
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.open()
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(self.pool.idle_count(), 0)
        caught.exception.close()
        self.assertTrue(self.handler.created[0].closed)

    def test_https_proxy_uses_tunnel_to_target_host(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"proxied")]
        proxy = urllib.request.ProxyHandler({"https": "http://127.0.0.1:7890"})
        opener = urllib.request.build_opener(proxy, self.handler)
        req = urllib.request.Request("https://api.example.test/user")
        with opener.open(req, timeout=5) as resp:
            self.assertEqual(resp.read(), b"proxied")
        conn = self.handler.created[0]
        self.assertEqual(conn.tunnel[0], "api.example.test")
        self.assertEqual(conn.requests[0]["selector"], "/user")

    def test_wiring_uses_pooled_handlers_for_github_and_ci_v4(self):
        fake_opener = MagicMock()
        fake_opener.open.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch.object(github_identity.urllib.request, "build_opener", return_value=fake_opener) as build:
            github_identity.github_json("https://github.com/login/device/code")
        self.assertTrue(any(isinstance(h, http_pool.PooledHTTPSHandler) for h in build.call_args.args))

        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = b"{}"
        fake_resp.read1.side_effect = [b"{}", b""]
        fake_opener.open.return_value.__enter__.return_value = fake_resp
        client = ci_v4.CiV4Client(base_url="https://ci.example.test", token="tok")
        req = urllib.request.Request("https://ci.example.test/ci/v4/jobs/x/log?offset=0&limit=8")
        with patch.object(ci_v4.urllib.request, "build_opener", return_value=fake_opener) as build:
            self.assertEqual(client._open(req, timeout_s=1.0, log_limit=8)[0], 200)
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(h, http_pool.PooledHTTPHandler) for h in handlers))
        self.assertTrue(any(isinstance(h, http_pool.PooledHTTPSHandler) for h in handlers))

    def test_timeout_on_reused_connection_is_not_retried(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"ok")]
        self.assertEqual(self.open()[1], b"ok")
        self.handler.behaviors = [("getresponse_error", TimeoutError("slow upstream")), FakeRawResponse(b"unused")]
        with self.assertRaises(TimeoutError):
            self.open()
        self.assertEqual(len(self.handler.created), 1)
        self.assertTrue(self.handler.created[0].closed)
        self.assertEqual(self.pool.idle_count(), 0)

    def test_non_stale_errors_are_not_retried_and_discard_connection(self):
        for exc in (http.client.LineTooLong("header"), ValueError("bad request")):
            with self.subTest(exc=type(exc).__name__):
                self.make()
                self.handler.behaviors = [FakeRawResponse(b"ok")]
                self.open()
                self.handler.behaviors = [("getresponse_error", exc), FakeRawResponse(b"unused")]
                with self.assertRaises(type(exc)):
                    self.open()
                self.assertEqual(len(self.handler.created), 1)
                self.assertTrue(self.handler.created[0].closed)

    def test_non_replayable_stream_body_is_not_retried(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"ok")]
        self.open()
        self.handler.behaviors = [ConnectionResetError("peer closed"), FakeRawResponse(b"unused")]
        req = urllib.request.Request(
            "https://api.example.test/upload",
            data=iter([b"chunk"]),
            headers={"Content-Length": "5"},
            method="POST",
        )
        with self.assertRaises(urllib.error.URLError):
            self.opener.open(req, timeout=5)
        self.assertEqual(len(self.handler.created), 1)
        self.assertTrue(self.handler.created[0].closed)

    def test_request_oserror_wrapped_as_urlerror_like_stdlib(self):
        self.make()
        self.handler.behaviors = [ConnectionRefusedError("refused")]
        with self.assertRaises(urllib.error.URLError) as caught:
            self.open()
        self.assertIsInstance(caught.exception.reason, ConnectionRefusedError)
        self.assertTrue(self.handler.created[0].closed)

    def test_lifo_evicts_expired_bottom_connections_on_acquire_and_release(self):
        now = [0.0]
        pool = http_pool.ConnectionPool(idle_ttl=25.0, max_idle=3, clock=lambda: now[0])

        class DummyConn:
            def __init__(self, idx):
                self.idx = idx
                self.closed = False

            def close(self):
                self.closed = True

        key = ("http", "example.test", "", "", None)
        conns = [DummyConn(i) for i in range(3)]
        for conn in conns:
            pool.release(key, conn)
        now[0] = 10.0
        top, reused = pool.acquire(key, lambda: DummyConn(99))
        self.assertTrue(reused)
        self.assertIs(top, conns[2])
        pool.release(key, top)
        now[0] = 30.0
        # conns[0] and conns[1] expired at t=25; reusing top must evict them.
        top2, reused2 = pool.acquire(key, lambda: DummyConn(99))
        self.assertTrue(reused2)
        self.assertIs(top2, conns[2])
        self.assertTrue(conns[0].closed)
        self.assertTrue(conns[1].closed)
        self.assertEqual(pool.idle_count(key), 0)
        pool.release(key, top2)
        # Releasing when max_idle is full of expired connections should evict stale ones first.
        pool.release(key, DummyConn(10))
        pool.release(key, DummyConn(11))
        now[0] = 60.0
        fresh = DummyConn(12)
        pool.release(key, fresh)
        self.assertFalse(fresh.closed)
        self.assertTrue(top2.closed)
        self.assertEqual(pool.idle_count(key), 1)

    def test_distinct_ssl_contexts_do_not_share_pooled_connections(self):
        pool = http_pool.ConnectionPool()
        ctx_a = ssl.create_default_context()
        ctx_b = ssl.create_default_context()
        h_a = FakeHTTPSHandler(pool, context=ctx_a)
        h_b = FakeHTTPSHandler(pool, context=ctx_b)
        h_a.behaviors = [FakeRawResponse(b"a")]
        h_b.behaviors = [FakeRawResponse(b"b")]
        op_a = urllib.request.build_opener(urllib.request.ProxyHandler({}), h_a)
        op_b = urllib.request.build_opener(urllib.request.ProxyHandler({}), h_b)
        with op_a.open("https://api.example.test/x", timeout=5) as resp:
            self.assertEqual(resp.read(), b"a")
        with op_b.open("https://api.example.test/x", timeout=5) as resp:
            self.assertEqual(resp.read(), b"b")
        self.assertEqual(len(h_a.created), 1)
        self.assertEqual(len(h_b.created), 1)
        self.assertEqual(pool.idle_count(), 2)

    def test_https_proxy_credentials_are_isolated_and_hashed_in_pool_key(self):
        self.make()
        self.handler.behaviors = [FakeRawResponse(b"one"), FakeRawResponse(b"two")]
        op1 = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": "http://alice:secret1@127.0.0.1:7890"}), self.handler
        )
        op2 = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": "http://bob:secret2@127.0.0.1:7890"}), self.handler
        )
        with op1.open("https://api.example.test/u", timeout=5) as resp:
            self.assertEqual(resp.read(), b"one")
        with op2.open("https://api.example.test/u", timeout=5) as resp:
            self.assertEqual(resp.read(), b"two")
        self.assertEqual(len(self.handler.created), 2)
        self.assertNotIn("Proxy-Authorization", self.handler.created[0].requests[0]["headers"])
        self.assertIn("Proxy-Authorization", self.handler.created[0].tunnel[1])
        keys_repr = repr(list(self.pool._idle.keys()))
        self.assertNotIn("secret1", keys_repr)
        self.assertNotIn("secret2", keys_repr)
        self.assertNotIn("Basic ", keys_repr)


class _KeepAliveServerHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = 0
    post_count = 0
    lock = threading.Lock()

    def handle(self):
        with _KeepAliveServerHandler.lock:
            _KeepAliveServerHandler.connections += 1
        super().handle()

    def do_GET(self):
        if self.path == "/slow":
            time.sleep(0.15)
        body = json.dumps({"path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        with _KeepAliveServerHandler.lock:
            _KeepAliveServerHandler.post_count += 1
            count = _KeepAliveServerHandler.post_count
        if count >= 2:
            time.sleep(0.35)
        body = json.dumps({"count": count}).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


class LoopbackHTTPTests(unittest.TestCase):
    def test_plain_http_reuses_connection_against_real_server(self):
        _KeepAliveServerHandler.connections = 0
        server = _QuietThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveServerHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        pool = http_pool.ConnectionPool()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), http_pool.PooledHTTPHandler(pool=pool))
        try:
            port = server.server_address[1]
            for path in ("/a", "/b"):
                with opener.open(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                    self.assertEqual(json.loads(resp.read()), {"path": path})
                self.assertTrue(resp.closed)
            self.assertEqual(_KeepAliveServerHandler.connections, 1)
        finally:
            pool.close_all()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_truncated_read1_does_not_pool_dead_connection(self):
        srv_sock = socket.socket()
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(5)
        port = srv_sock.getsockname()[1]

        def serve_once():
            conn, _ = srv_sock.accept()
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nhello")
            finally:
                conn.close()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        pool = http_pool.ConnectionPool()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), http_pool.PooledHTTPHandler(pool=pool))
        try:
            with opener.open(f"http://127.0.0.1:{port}/trunc", timeout=2) as resp:
                chunks = []
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            self.assertEqual(b"".join(chunks), b"hello")
            self.assertEqual(pool.idle_count(), 0)
            self.assertTrue(resp.closed)
        finally:
            pool.close_all()
            srv_sock.close()
            thread.join(timeout=5)

    def test_unset_timeout_resets_previous_short_timeout_on_reused_connection(self):
        _KeepAliveServerHandler.connections = 0
        server = _QuietThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveServerHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        pool = http_pool.ConnectionPool()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), http_pool.PooledHTTPHandler(pool=pool))
        try:
            port = server.server_address[1]
            with opener.open(f"http://127.0.0.1:{port}/fast", timeout=0.05) as resp:
                self.assertEqual(json.loads(resp.read()), {"path": "/fast"})
            # No explicit timeout: must reset socket timeout back to default instead of inheriting 0.05s.
            with opener.open(f"http://127.0.0.1:{port}/slow") as resp:
                self.assertEqual(json.loads(resp.read()), {"path": "/slow"})
            self.assertEqual(_KeepAliveServerHandler.connections, 1)
        finally:
            pool.close_all()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_slow_response_timeout_does_not_duplicate_post_on_reused_connection(self):
        _KeepAliveServerHandler.connections = 0
        _KeepAliveServerHandler.post_count = 0
        server = _QuietThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveServerHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        pool = http_pool.ConnectionPool()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), http_pool.PooledHTTPHandler(pool=pool))
        try:
            port = server.server_address[1]
            req1 = urllib.request.Request(f"http://127.0.0.1:{port}/submit", data=b"a", method="POST")
            with opener.open(req1, timeout=2.0) as resp:
                self.assertEqual(json.loads(resp.read()), {"count": 1})
            req2 = urllib.request.Request(f"http://127.0.0.1:{port}/submit", data=b"b", method="POST")
            with self.assertRaises(TimeoutError):
                opener.open(req2, timeout=0.12)
            time.sleep(0.05)
            self.assertEqual(_KeepAliveServerHandler.post_count, 2)
            self.assertEqual(_KeepAliveServerHandler.connections, 1)
            self.assertEqual(pool.idle_count(), 0)
        finally:
            pool.close_all()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_stale_retry_uses_fresh_connection_even_when_multiple_idle_sockets_are_dead(self):
        import http.client

        class _DeadThenFreshHandler(http_pool.PooledHTTPHandler):
            def __init__(self, pool, factory_calls):
                super().__init__(pool=pool)
                self._factory_calls = factory_calls

            def _new_connection(self, host, timeout):
                self._factory_calls.append(host)
                return _StubConn(host, timeout, fail_once=False)

        class _StubResp:
            status = 200
            reason = "OK"
            headers = {}
            will_close = False
            length = 0
            chunked = False
            closed = False

            def isclosed(self):
                return True

            def read(self, amt=None):
                return b'{"ok":true}'

            def close(self):
                self.closed = True

        class _StubConn:
            def __init__(self, host, timeout, *, fail_once):
                self.host = host
                self.timeout = timeout
                self.sock = None
                self.fail_once = fail_once
                self.closed = False

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                if self.fail_once:
                    raise http.client.RemoteDisconnected("peer closed idle socket")
                return _StubResp()

            def close(self):
                self.closed = True

        pool = http_pool.ConnectionPool(idle_ttl=25.0, max_idle=6)
        factory_calls = []
        handler = _DeadThenFreshHandler(pool, factory_calls)
        key = ("http", "127.0.0.1:8782", "", "", None)
        dead1 = _StubConn("127.0.0.1:8782", 5.0, fail_once=True)
        dead2 = _StubConn("127.0.0.1:8782", 5.0, fail_once=True)
        pool.release(key, dead1)
        pool.release(key, dead2)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), handler)
        req = urllib.request.Request("http://127.0.0.1:8782/ci/v4/jobs", data=b"payload", method="POST")
        with opener.open(req, timeout=5.0) as resp:
            self.assertEqual(resp.read(), b'{"ok":true}')
        # Retry must have opened a genuinely fresh connection instead of popping dead1 from the pool.
        self.assertEqual(factory_calls, ["127.0.0.1:8782"])
        self.assertTrue(dead2.closed)


if __name__ == "__main__":
    unittest.main()
