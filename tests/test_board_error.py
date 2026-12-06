import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web import handler_get
from web import logging_util
from web.handler_get import GetRoutesMixin


def _close_jsonl_loggers():
    """Release file handles held by cached JSONL loggers so temp dirs can be removed on Windows."""
    for logger in list(logging_util._LOGGER_CACHE.values()):
        for log_handler in list(logger.handlers):
            log_handler.close()
            logger.removeHandler(log_handler)
    logging_util._LOGGER_CACHE.clear()


class _BoardHandler(GetRoutesMixin):
    def __init__(self, app):
        self.APP = app
        self.response = None
        self.logged = []
        self.reply_calls = 0
        self.public_json_calls = 0
        self.public_json_catalogue = None
        self.write_error = None

    def reply(self, status, body):
        self.reply_calls += 1
        if self.write_error is not None:
            raise self.write_error
        self.response = (status, body)
        return self.response

    def public_json(self, payload, catalogue=False):
        self.public_json_calls += 1
        self.public_json_catalogue = catalogue
        if self.write_error is not None:
            raise self.write_error
        self.response = (200, json.dumps(payload).encode("utf-8"))
        return self.response

    def log_error(self, message, *args):
        self.logged.append((message, args))


def _handler_raising(exc):
    def board_snapshot(_desk):
        raise exc

    return _BoardHandler(SimpleNamespace(board_snapshot=board_snapshot))


def _handler_succeeding(payload):
    return _BoardHandler(SimpleNamespace(
        board_snapshot=lambda _desk: {"snapshot": True},
        task_page=lambda _desk, _data, _query: payload,
        catalogue_status=lambda _desk, _data, _query: payload,
    ))


def _call_board(handler, path="/api/task-page", query="lang=en"):
    url = urlsplit(f"{path}?{query}")
    return handler._get_api_board(SimpleNamespace(slug="goldbach"), path, url)


class BoardInternalErrorTests(unittest.TestCase):
    def test_non_sqlite_error_returns_500_without_escaping(self):
        handler = _handler_raising(RuntimeError("dirty task data: missing 'points'"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertEqual(body, b'{"error":"board_internal_error"}')
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": "board_internal_error"})

    def test_sqlite_operational_error_still_returns_503(self):
        handler = _handler_raising(sqlite3.OperationalError("database is locked"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 503)
        self.assertEqual(body, b'{"error":"board unavailable"}')

    def test_internal_error_emits_structured_event_with_traceback(self):
        handler = _handler_raising(RuntimeError("boom"))
        with patch.object(handler_get, "emit_event") as emit:
            _call_board(handler)
        self.assertEqual(emit.call_count, 1)
        args, kwargs = emit.call_args
        self.assertEqual(args[0], "board_internal_error")
        self.assertEqual(kwargs.get("level"), "ERROR")
        trace_fields = [value for key, value in kwargs.items() if "traceback" in key.lower() and isinstance(value, str)]
        self.assertTrue(trace_fields, f"no traceback field in {kwargs}")
        self.assertTrue(
            any("Traceback" in value and "RuntimeError" in value for value in trace_fields),
            f"traceback field lacks traceback text: {trace_fields}",
        )

    def test_exception_message_is_not_leaked_to_client(self):
        secret = "secret-token-abcdef"
        handler = _handler_raising(RuntimeError(f"boom {secret}"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertNotIn(secret.encode("utf-8"), body)
        self.assertNotIn(b"boom", body)

    def test_event_record_is_written_to_events_jsonl(self):
        handler = _handler_raising(RuntimeError("boom"))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with patch.dict(os.environ, {"LOG_DIR": tmp}, clear=False):
                _call_board(handler)
            lines = [line for line in Path(tmp, "events.jsonl").read_text(encoding="utf-8").splitlines() if line]
            _close_jsonl_loggers()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["event"], "board_internal_error")
        self.assertEqual(record["level"], "ERROR")
        self.assertEqual(record["desk"], "goldbach")
        self.assertEqual(record["path"], "/api/task-page")
        self.assertIn("RuntimeError", record["detail"])
        self.assertIn("Traceback", record["traceback"])
        self.assertIn("request_id", record)


    def test_data_phase_failure_emits_exactly_one_event_with_traceback(self):
        handler = _handler_raising(RuntimeError("boom"))
        with patch.object(handler_get, "emit_event") as emit:
            _call_board(handler)
        self.assertEqual(emit.call_count, 1)
        args, kwargs = emit.call_args
        self.assertEqual(args[0], "board_internal_error")
        self.assertEqual(kwargs["level"], "ERROR")
        self.assertEqual(kwargs["desk"], "goldbach")
        self.assertEqual(kwargs["path"], "/api/task-page")
        self.assertIn("RuntimeError", kwargs["detail"])
        self.assertIn("Traceback", kwargs["traceback"])
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)
        self.assertEqual(len(handler.logged), 1)

    def test_log_error_failure_still_returns_500_without_escaping(self):
        handler = _handler_raising(RuntimeError("dirty task data: missing 'points'"))

        def exploding_log_error(message, *args):
            raise OSError("stderr is closed")

        handler.log_error = exploding_log_error
        with patch.object(handler_get, "emit_event") as emit:
            _call_board(handler)
        self.assertEqual(emit.call_count, 1)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertEqual(body, b'{"error":"board_internal_error"}')
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": "board_internal_error"})
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)

    def test_emit_event_failure_still_returns_500_without_escaping(self):
        handler = _handler_raising(RuntimeError("boom"))
        with patch.object(handler_get, "emit_event", side_effect=RuntimeError("logging backend down")):
            _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertEqual(body, b'{"error":"board_internal_error"}')
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": "board_internal_error"})
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)

    def test_invalid_query_still_returns_400(self):
        handler = _handler_succeeding({"tasks": []})
        _call_board(handler, query="lang=en&bogus=1")
        status, body = handler.response
        self.assertEqual(status, 400)
        self.assertEqual(body, b'{"error":"invalid board query"}')
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)

    def test_success_path_writes_once_without_events(self):
        handler = _handler_succeeding({"tasks": []})
        with patch.object(handler_get, "emit_event") as emit:
            _call_board(handler)
        emit.assert_not_called()
        status, body = handler.response
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"tasks": []})
        self.assertEqual(handler.public_json_calls, 1)
        self.assertFalse(handler.public_json_catalogue)
        self.assertEqual(handler.reply_calls, 0)

    def test_catalogue_status_success_path_keeps_catalogue_flag(self):
        handler = _handler_succeeding({"view": "compact"})
        _call_board(handler, path="/api/catalogue-status", query="view=compact")
        status, body = handler.response
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"view": "compact"})
        self.assertEqual(handler.public_json_calls, 1)
        self.assertTrue(handler.public_json_catalogue)
        self.assertEqual(handler.reply_calls, 0)


class BoardWritePhaseTests(unittest.TestCase):
    def test_disconnect_while_writing_success_response_emits_no_event(self):
        handler = _handler_succeeding({"tasks": []})
        handler.write_error = BrokenPipeError("client went away")
        with patch.object(handler_get, "emit_event") as emit:
            with self.assertRaises(BrokenPipeError):
                _call_board(handler)
        emit.assert_not_called()
        self.assertEqual(handler.public_json_calls, 1)
        self.assertEqual(handler.reply_calls, 0)
        self.assertEqual(handler.logged, [])

    def test_disconnect_while_writing_error_response_does_not_double_write(self):
        handler = _handler_raising(RuntimeError("dirty task data: missing 'points'"))
        handler.write_error = ConnectionResetError("connection reset by peer")
        with patch.object(handler_get, "emit_event") as emit:
            with self.assertRaises(ConnectionResetError):
                _call_board(handler)
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(emit.call_args[0][0], "board_internal_error")
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)

    def test_disconnect_while_writing_sqlite_503_emits_no_event(self):
        handler = _handler_raising(sqlite3.OperationalError("database is locked"))
        handler.write_error = TimeoutError("timed out")
        with patch.object(handler_get, "emit_event") as emit:
            with self.assertRaises(TimeoutError):
                _call_board(handler)
        emit.assert_not_called()
        self.assertEqual(handler.reply_calls, 1)
        self.assertEqual(handler.public_json_calls, 0)


if __name__ == "__main__":
    unittest.main()
