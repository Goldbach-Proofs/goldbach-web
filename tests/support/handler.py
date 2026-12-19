"""In-memory control-plane request and response. Pass bytes for signed bodies."""

import io
import json


class FakeHandler:
    def __init__(
        self,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        token: str = "",
        headers: dict[str, str] | None = None,
    ):
        self.command = method
        self.path = path
        if isinstance(body, bytes):
            raw = body
        elif body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            raw = b""
        self.rfile = io.BytesIO(raw)
        self.headers: dict[str, str] = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        if headers:
            self.headers.update(headers)
        self.status = 0
        self.resp_body = b""
        self.close_connection = False

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.response_options = kwargs
        self.status = status
        self.resp_body = body if isinstance(body, bytes) else str(body).encode("utf-8")

    def json(self):
        return json.loads(self.resp_body.decode("utf-8"))


def console_request(router, path, token="", status=200):
    if not path.startswith("/"):
        path = "/api/v1/console/" + path
    handler = FakeHandler("GET", path, token=token)
    router.handle_request(handler, "GET")
    if handler.status != status:
        raise AssertionError((handler.status, handler.json()))
    return handler.json()
