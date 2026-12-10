"""Serve a release to the host reverse proxy over its slot's Unix socket."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import os
from pathlib import Path
import socket
import socketserver
import sys
from threading import Thread
from uuid import uuid4
sys.path.insert(0, "/app/ops")
from runtime import request_handler


class Gateway(socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True, *, max_workers=None):
        workers = max_workers or int(os.getenv("GOLDBACH_MAX_WORKERS", "64"))
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="http-worker")
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def process_request(self, request, client_address):
        self._pool.submit(self.process_request_thread, request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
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


def serve_slot(path):
    request_handler()
    candidate = path.with_name(f".site-{uuid4().hex}.sock")
    try:
        with Gateway(str(candidate), None) as server:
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
                candidate.chmod(0o666)
                candidate.replace(path)
                worker.join()
            finally:
                server.shutdown()
                worker.join()
    finally:
        candidate.unlink(missing_ok=True)


if __name__ == "__main__":
    serve_slot(Path("/socket/site.sock"))
