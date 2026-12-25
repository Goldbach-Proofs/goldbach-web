import importlib.util
import io
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import ROOT
OPS = ROOT / "ops"
sys.path.insert(0, str(OPS))
MODULE = OPS / "compose" / "socket_server.py"

HAS_UNIX_STREAM_SERVER = hasattr(socketserver, "UnixStreamServer")


class TcpStreamServer(socketserver.TCPServer):
    """Stands in for socketserver.UnixStreamServer on platforms without AF_UNIX."""


def socketserver_for_import():
    """Return socketserver itself, or a private copy that adds a Unix stream
    server stand-in. The stdlib module itself is never mutated."""
    if HAS_UNIX_STREAM_SERVER:
        return socketserver
    stand_in = types.ModuleType("socketserver")
    stand_in.__dict__.update(socketserver.__dict__)
    stand_in.UnixStreamServer = TcpStreamServer
    return stand_in


def load_socket_server():
    """Import the module under test and put every global it needed back."""
    previous_runtime = sys.modules.get("runtime")
    runtime_stub = types.ModuleType("runtime")
    runtime_stub.request_handler = lambda: None
    sys.modules["runtime"] = runtime_stub
    previous_socketserver = sys.modules["socketserver"]
    sys.modules["socketserver"] = socketserver_for_import()
    try:
        spec = importlib.util.spec_from_file_location("socket_server", MODULE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.modules["socketserver"] = previous_socketserver
        if previous_runtime is None:
            del sys.modules["runtime"]
        else:
            sys.modules["runtime"] = previous_runtime
    return module


socket_server = load_socket_server()


def close_server(server):
    server.server_close()


def remove_socket_path(path, directory):
    Path(path).unlink(missing_ok=True)
    os.rmdir(directory)


def stop_serving(server, thread):
    server.shutdown()
    thread.join(5)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


class Recorder:
    """Request handler that records concurrency and can block until released."""

    def __init__(self, duration=0.0, block=False):
        self.duration = duration
        self.block = block
        self.condition = threading.Condition(threading.RLock())
        self.active = 0
        self.peak = 0
        self.started = 0
        self.finished = 0
        self.gates = []

    def serve(self, request, address, server):
        with self.condition:
            gate = threading.Event()
            self.active += 1
            self.started += 1
            self.peak = max(self.peak, self.active)
            self.gates.append(gate)
            self.condition.notify_all()
        try:
            if self.block:
                gate.wait(5)
            elif self.duration:
                time.sleep(self.duration)
        finally:
            with self.condition:
                self.active -= 1
                self.finished += 1
                self.condition.notify_all()

    def state(self):
        with self.condition:
            return self.active, self.peak, self.started, self.finished

    def wait_for(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        with self.condition:
            while not predicate(self) and time.monotonic() < deadline:
                self.condition.wait(max(0.0, deadline - time.monotonic()))
            return self.state()

    def release(self, index=None):
        with self.condition:
            gates = list(self.gates)
        if index is None:
            for gate in gates:
                gate.set()
        else:
            gates[index].set()


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("GOLDBACH_MAX_WORKERS", None)
        self.socket_path = None

    def server_address(self):
        """Bind the kind of address production binds: a Unix socket path when the
        platform has AF_UNIX servers, a loopback TCP endpoint otherwise."""
        if not HAS_UNIX_STREAM_SERVER:
            return ("127.0.0.1", 0)
        directory = tempfile.mkdtemp()
        self.socket_path = os.path.join(directory, "gw.sock")
        self.addCleanup(remove_socket_path, self.socket_path, directory)
        return self.socket_path

    def start_server(self, serve, **kwargs):
        handler = patch.object(socket_server, "request_handler", lambda: serve)
        handler.start()
        self.addCleanup(handler.stop)
        server = socket_server.Gateway(self.server_address(), None, **kwargs)
        self.addCleanup(close_server, server)
        return server

    def serve_in_thread(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(stop_serving, server, thread)
        return thread

    def connect(self, server):
        if self.socket_path is None:
            client = socket.create_connection(server.server_address, timeout=5)
        else:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect(self.socket_path)
        self.addCleanup(client.close)
        return client


class GatewayErrorTests(unittest.TestCase):
    def test_gateway_handle_error_suppresses_disconnect_tracebacks(self):
        gateway = socket_server.Gateway.__new__(socket_server.Gateway)
        for exc_cls in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, RuntimeError):
            with self.subTest(exc_cls=exc_cls), patch("sys.stderr", new_callable=io.StringIO) as buf:
                try:
                    raise exc_cls("test failure")
                except exc_cls:
                    gateway.handle_error(None, ("127.0.0.1", 12345))
                if exc_cls is RuntimeError:
                    self.assertIn("RuntimeError: test failure", buf.getvalue())
                else:
                    self.assertEqual(buf.getvalue(), "")


class WorkerCountTests(GatewayTestCase):
    def test_default_worker_count_is_64(self):
        server = self.start_server(Recorder().serve)
        self.assertEqual(server._pool._max_workers, 64)

    def test_env_var_overrides_default(self):
        os.environ["GOLDBACH_MAX_WORKERS"] = "7"
        server = self.start_server(Recorder().serve)
        self.assertEqual(server._pool._max_workers, 7)

    def test_explicit_max_workers_takes_precedence_over_env(self):
        os.environ["GOLDBACH_MAX_WORKERS"] = "7"
        server = self.start_server(Recorder().serve, max_workers=3)
        self.assertEqual(server._pool._max_workers, 3)

    def test_request_queue_size_stays_128(self):
        self.assertEqual(socket_server.Gateway.request_queue_size, 128)


class ConcurrencyTests(GatewayTestCase):
    def fake_clock(self):
        return self.enterContext(patch.object(socket_server, "monotonic_ns", return_value=0))

    def test_gateway_counts_queue_wait_once_per_started_connection(self):
        clock = self.fake_clock()
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=1, max_queued=1)
        self.addCleanup(recorder.release)

        def check_route():
            clock.return_value = 1_000_000_000
            return True

        server.route_active = check_route
        self.connect(server)
        server.handle_request()
        self.assertEqual(recorder.wait_for(lambda r: r.started == 1)[2], 1)
        server.route_active = None
        clock.return_value = 2_000_000_000
        self.connect(server)
        server.handle_request()
        # A scrape sees the ongoing queue occupancy before wait_ms counts it.
        clock.return_value = 3_250_000_000
        current = server.gateway_stats()
        self.assertEqual((current["busy"], current["pending"], current["started"]), (1, 1, 1))
        self.assertEqual((current["busy_ms"], current["pending_ms"], current["wait_ms"]), (2250, 2250, 1000))
        self.assertEqual(server.gateway_stats(), current)
        recorder.release(0)
        self.assertEqual(recorder.wait_for(lambda r: r.started == 2)[2], 2)
        clock.return_value = 4_000_000_000
        recorder.release()
        self.assertTrue(wait_until(lambda: server.gateway_stats()["busy"] == 0))
        clock.return_value = 4_500_000_000
        result = server.gateway_stats()
        self.assertEqual((result["over_1s"], result["wait_ms"], result["max_wait_ms"]), (1, 2250, 1250))
        self.assertEqual((result["pending"], result["busy"], result["started"]), (0, 0, 2))
        self.assertEqual((result["rejected"], result["cancelled"]), (0, 0))
        self.assertEqual((result["busy_ms"], result["pending_ms"], result["saturated_ms"]), (3000, 2250, 3000))
        self.assertEqual(result["uptime_seconds"], 4.5)

    def test_shutdown_releases_a_queued_socket_without_starting_its_handler(self):
        clock = self.fake_clock()
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=1, max_queued=1)
        self.addCleanup(recorder.release)
        self.connect(server)
        server.handle_request()
        self.assertEqual(recorder.wait_for(lambda r: r.started == 1)[2], 1)
        queued = self.connect(server)
        server.handle_request()
        self.assertEqual(server.gateway_stats()["pending"], 1)
        clock.return_value = 1_000_000_000
        server.server_close()
        queued.settimeout(3)
        self.assertEqual(queued.recv(1), b"")
        stats = server.gateway_stats()
        self.assertEqual((stats["cancelled"], stats["pending"], stats["busy"]), (1, 0, 1))
        clock.return_value = 2_000_000_000
        recorder.release()
        self.assertTrue(wait_until(lambda: server.gateway_stats()["busy"] == 0))
        stats = server.gateway_stats()
        self.assertEqual((stats["started"], stats["wait_ms"]), (1, 0))
        self.assertEqual((stats["busy_ms"], stats["pending_ms"], stats["saturated_ms"]), (2000, 1000, 2000))

    def test_failed_submission_frees_capacity_for_the_next_connection(self):
        clock = self.fake_clock()

        def fail(*args):
            clock.return_value = 1_000_000_000
            raise RuntimeError("stopped")

        recorder = Recorder()
        server = self.start_server(recorder.serve, max_workers=1, max_queued=0)
        client = self.connect(server)
        request, address = server.get_request()
        with patch.object(server._pool, "submit", side_effect=fail):
            with self.assertRaises(RuntimeError):
                server.process_request(request, address)
        client.settimeout(3)
        self.assertEqual(client.recv(1), b"")
        clock.return_value = 2_000_000_000
        stats = server.gateway_stats()
        self.assertEqual((stats["pending"], stats["pending_ms"], stats["busy_ms"], stats["wait_ms"]), (0, 1000, 0, 0))
        self.connect(server)
        server.handle_request()
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 1)[-1], 1)
        self.assertEqual(server.gateway_stats()["rejected"], 0)

    def test_queued_request_uses_maintenance_handler_after_hold(self):
        clock = self.fake_clock()
        active, maintenance = Recorder(block=True), Recorder()
        server = self.start_server(active.serve, max_workers=1, max_queued=1)
        self.addCleanup(active.release)
        # Accept both connections explicitly so the second is in the worker queue.
        self.connect(server)
        server.handle_request()
        self.assertEqual(active.wait_for(lambda r: r.started == 1)[2], 1)
        clock.return_value = 1_000_000_000
        server.route_active = lambda: True
        self.connect(server)
        server.handle_request()
        clock.return_value = 2_000_000_000
        server.route_active = lambda: False
        arrivals = []

        def held(request, address, gateway):
            arrivals.append(gateway.connection.arrived_active)
            maintenance.serve(request, address, gateway)

        with patch.object(socket_server, "request_handler", return_value=held):
            active.release()
            self.assertEqual(maintenance.wait_for(lambda r: r.finished == 1)[3], 1)
        self.assertEqual(active.state()[2:], (1, 1))
        self.assertEqual(arrivals, [True])
        self.assertTrue(wait_until(lambda: server.gateway_stats()["busy"] == 0))
        stats = server.gateway_stats()
        self.assertEqual((stats["busy_ms"], stats["pending_ms"], stats["saturated_ms"]), (2000, 1000, 2000))
        fresh = self.start_server(maintenance.serve, max_workers=1).gateway_stats()
        self.assertEqual((fresh["uptime_seconds"], fresh["busy_ms"], fresh["pending_ms"], fresh["saturated_ms"]),
                         (0, 0, 0, 0))

    def test_occupancy_accumulates_across_scrapes_and_between_them(self):
        clock = self.fake_clock()
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=2)
        self.addCleanup(recorder.release)
        self.connect(server)
        server.handle_request()
        self.assertEqual(recorder.wait_for(lambda r: r.started == 1)[2], 1)
        clock.return_value = 1_000_000_000
        before = server.gateway_stats()
        self.assertEqual((before["busy"], before["busy_ms"], before["saturated_ms"]), (1, 1000, 0))

        # The second worker starts and finishes entirely between two scrapes.
        second = self.connect(server)
        server.handle_request()
        self.assertEqual(recorder.wait_for(lambda r: r.started == 2)[2], 2)
        clock.return_value = 3_000_000_000
        recorder.release(1)
        self.assertEqual(second.recv(1), b"")
        clock.return_value = 4_000_000_000
        after = server.gateway_stats()
        self.assertEqual((after["busy"], after["busy_ms"], after["saturated_ms"]), (1, 6000, 2000))
        self.assertEqual(after["uptime_seconds"] - before["uptime_seconds"], 3)
        recorder.release()
        self.assertTrue(wait_until(lambda: server.gateway_stats()["busy"] == 0))

    def test_bounded_workers_queue_extra_requests_and_close_cleanly(self):
        clock = self.fake_clock()
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=2)
        self.serve_in_thread(server)
        self.addCleanup(recorder.release)
        clients = [self.connect(server) for _ in range(5)]
        self.assertEqual(recorder.wait_for(lambda r: r.started == 2), (2, 2, 2, 0))
        self.assertTrue(wait_until(lambda: server.gateway_stats()["pending"] == 3))
        self.assertEqual(recorder.state(), (2, 2, 2, 0))
        # Start one queued connection per second, keeping both workers occupied.
        for step in range(1, 4):
            clock.return_value = step * 1_000_000_000
            recorder.release(step - 1)
            self.assertEqual(recorder.wait_for(lambda r: r.started == step + 2), (2, 2, step + 2, step))
        clock.return_value = 4_000_000_000
        recorder.release()
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 5), (0, 2, 5, 5))
        self.assertTrue(wait_until(lambda: server.gateway_stats()["busy"] == 0))
        stats = server.gateway_stats()
        self.assertEqual((stats["busy_ms"], stats["pending_ms"], stats["saturated_ms"]), (8000, 6000, 4000))
        self.assertEqual(stats["wait_ms"], stats["pending_ms"])
        self.assertTrue(all(client.fileno() >= 0 for client in clients))

    def test_process_request_returns_without_waiting_for_a_worker(self):
        duration = 0.25
        recorder = Recorder(duration=duration)
        server = self.start_server(recorder.serve, max_workers=2)
        submit_seconds = []
        original = server.process_request

        def timed_process_request(request, client_address):
            started = time.monotonic()
            original(request, client_address)
            submit_seconds.append(time.monotonic() - started)

        server.process_request = timed_process_request
        self.serve_in_thread(server)
        total = 8
        for _ in range(total):
            self.connect(server)
        self.assertEqual(recorder.wait_for(lambda r: r.finished == total), (0, 2, total, total))
        self.assertTrue(wait_until(lambda: len(submit_seconds) == total))
        self.assertLess(max(submit_seconds), duration / 2)
        self.assertLess(sum(submit_seconds), total * duration / 2)

    def test_server_close_shuts_the_pool_down(self):
        server = self.start_server(Recorder().serve, max_workers=1)
        started = threading.Event()
        running_gate = threading.Event()

        def block():
            started.set()
            running_gate.wait(5)

        running = server._pool.submit(block)
        self.assertTrue(started.wait(5))
        queued = server._pool.submit(lambda: None)
        server.server_close()
        self.assertTrue(queued.cancelled())
        with self.assertRaises(RuntimeError):
            server._pool.submit(lambda: None)
        running_gate.set()
        self.assertIsNone(running.result(5))

    def test_handler_error_releases_the_worker_and_keeps_serving(self):
        clock = self.fake_clock()
        recorder = Recorder()
        errors = []
        remaining_failures = [2]

        def serve(request, address, server):
            clock.return_value += 1_000_000_000
            recorder.serve(request, address, server)
            if remaining_failures[0]:
                remaining_failures[0] -= 1
                raise RuntimeError("handler failed")

        server = self.start_server(serve, max_workers=1)
        server.handle_error = lambda request, client_address: errors.append(client_address)
        self.serve_in_thread(server)
        clients = [self.connect(server) for _ in range(4)]
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 4), (0, 1, 4, 4))
        self.assertTrue(wait_until(lambda: len(errors) == 2))
        self.assertEqual(len(errors), 2)
        for client in clients:
            client.settimeout(5)
            self.assertEqual(client.recv(1), b"")
        stats = server.gateway_stats()
        self.assertEqual((stats["busy"], stats["busy_ms"], stats["saturated_ms"]), (0, 4000, 4000))

    def test_bounded_pending_queue_returns_503_when_overloaded(self):
        clock = self.fake_clock()
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=1, max_queued=1)
        self.serve_in_thread(server)
        self.addCleanup(recorder.release)

        # Client 1 occupies the worker; client 2 fills the single queued slot.
        c1 = self.connect(server)
        self.assertEqual(recorder.wait_for(lambda r: r.started == 1), (1, 1, 1, 0))
        clock.return_value = 1_000_000_000
        c2 = self.connect(server)
        self.assertTrue(wait_until(lambda: server.gateway_stats()["pending"] == 1))

        # Client 3 exceeds max_workers + max_queued and gets immediate 503 backpressure.
        clock.return_value = 2_000_000_000
        c3 = self.connect(server)
        c3.settimeout(5)
        raw = b""
        while True:
            chunk = c3.recv(4096)
            if not chunk:
                break
            raw += chunk
        self.assertIn(b"HTTP/1.1 503 Service Unavailable", raw)
        self.assertIn(b"Retry-After: 2", raw)
        self.assertIn(b'{"error":"server_overloaded"}', raw)
        clock.return_value = 3_000_000_000
        stats = server.gateway_stats()
        self.assertEqual((stats["workers"], stats["max_queued"]), (1, 1))
        self.assertEqual((stats["busy"], stats["pending"], stats["rejected"]), (1, 1, 1))
        self.assertEqual((stats["busy_ms"], stats["pending_ms"], stats["saturated_ms"]), (3000, 2000, 3000))

        # Once c1 and c2 finish, slots recover and a new client is accepted cleanly.
        recorder.release(0)
        self.assertEqual(recorder.wait_for(lambda r: r.started == 2), (1, 1, 2, 1))
        recorder.release(1)
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 2), (0, 1, 2, 2))
        c4 = self.connect(server)
        self.assertEqual(recorder.wait_for(lambda r: r.started == 3), (1, 1, 3, 2))
        recorder.release()
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 3), (0, 1, 3, 3))
        self.assertTrue(c1.fileno() >= 0 and c2.fileno() >= 0 and c4.fileno() >= 0)

    def test_socket_mode_validation_and_env_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOLDBACH_SOCKET_MODE", None)
            self.assertEqual(socket_server._socket_mode(), 0o666)
        for raw, expected in (("0660", 0o660), ("660", 0o660), ("0600", 0o600), ("0666", 0o666)):
            with patch.dict(os.environ, {"GOLDBACH_SOCKET_MODE": raw}):
                self.assertEqual(socket_server._socket_mode(), expected)
        for bad in ("0777", "0770", "04660", "0444", "0640", "not-octal"):
            with patch.dict(os.environ, {"GOLDBACH_SOCKET_MODE": bad}):
                with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                    socket_server._socket_mode()


@unittest.skipUnless(HAS_UNIX_STREAM_SERVER, "requires Unix sockets and POSIX signals")
class SlotShutdownTests(unittest.TestCase):
    def test_sigterm_stops_the_runner_cleanly(self):
        script = """
import pathlib
import runpy
import sys
import types

runtime = types.ModuleType('runtime')
runtime.request_handler = lambda: None
sys.modules['runtime'] = runtime
path = pathlib.Path(sys.argv[2])
original_path = pathlib.Path
pathlib.Path = lambda value: path if value == '/socket/site.sock' else original_path(value)
runpy.run_path(sys.argv[1], run_name='__main__')
"""
        env = dict(os.environ, WEB_ENV="local")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "site.sock"
            with subprocess.Popen([sys.executable, "-c", script, str(MODULE), str(path)], env=env) as child:
                try:
                    self.assertTrue(wait_until(lambda: path.exists() or child.poll() is not None))
                    self.assertTrue(path.is_socket(), f"runner exited before startup: {child.poll()}")
                    child.terminate()
                    self.assertEqual(child.wait(timeout=5), 0)
                finally:
                    if child.poll() is None:
                        child.kill()


if __name__ == "__main__":
    unittest.main()
