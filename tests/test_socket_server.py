import importlib.util
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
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
    def test_bounded_workers_queue_extra_requests_and_close_cleanly(self):
        recorder = Recorder(block=True)
        server = self.start_server(recorder.serve, max_workers=2)
        self.serve_in_thread(server)
        self.addCleanup(recorder.release)
        clients = [self.connect(server) for _ in range(5)]
        self.assertEqual(recorder.wait_for(lambda r: r.started == 2), (2, 2, 2, 0))
        time.sleep(0.2)
        self.assertEqual(recorder.state(), (2, 2, 2, 0))
        recorder.release(0)
        self.assertEqual(recorder.wait_for(lambda r: r.started == 3), (2, 2, 3, 1))
        recorder.release()
        self.assertEqual(recorder.wait_for(lambda r: r.finished == 5), (0, 2, 5, 5))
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
        recorder = Recorder()
        errors = []
        remaining_failures = [2]

        def serve(request, address, server):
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


if __name__ == "__main__":
    unittest.main()
