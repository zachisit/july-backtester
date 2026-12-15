# tests/test_api_key_redaction_578.py
"""
#578: a failed Polygon request never writes the API key to a log line.

Each reader is made to fail for real. A scripted HTTP server on 127.0.0.1 (no
external network) answers 429 or 503, drops the connection, or sends headers
urllib3 cannot parse, and the request goes through the real requests/urllib3
stack, so the exception text is the one a live run logs. Every record from
every logger, DEBUG and up, is captured and searched for the fake key.
"""
import importlib.util
import logging
import os
import socket
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

from helpers import caching, survivorship
from helpers.redaction import redact_api_key
from services import futures_service as fs
from services import polygon_service as ps

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAKE_KEY = "FAKEKEY578"
STATUSES = [429, 503]
DROP = "drop"          # the server closes the connection without answering
BAD_HEADERS = "bad"    # a 200 whose header block has a line with no colon
REFUSED = "refused"    # nothing listens on the port
CONFIG = {"timeframe": "D", "timeframe_multiplier": 1, "price_adjustment": "none",
          "polygon_max_retries": 2}


class _Server:
    """Answers every GET with ``status`` and an empty JSON body, drops the
    connection (DROP) or sends a malformed header block (BAD_HEADERS).
    Records each request path."""

    def __init__(self, status):
        self.paths = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.paths.append(self.path)
                if status == DROP:
                    return
                if status == BAD_HEADERS:
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nNoColonHere\r\n\r\n{}")
                    return
                body = b"{}"
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _free_port():
    """A port nothing listens on: bound, then released."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def records(caplog):
    """Every record at every level, urllib3's included."""
    caplog.set_level(logging.DEBUG)
    for name in ("urllib3.connection", "urllib3.connectionpool", "urllib3.util.retry"):
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


@pytest.fixture
def polygon(monkeypatch, tmp_path):
    """Points polygon_service at a local server, with 2 retries and no backoff."""
    monkeypatch.setenv("POLYGON_API_KEY", FAKE_KEY)
    monkeypatch.setattr(ps, "get_cached_data", lambda *args: None)
    monkeypatch.setattr(ps, "set_cached_data", lambda *args: None)
    monkeypatch.setattr(caching, "CACHE_DIR", str(tmp_path))     # get_splits' cache
    monkeypatch.setattr(ps, "_BACKOFF_FACTOR", 0)
    ps._mounted_retries = None
    ps._mount_retry_adapter(CONFIG["polygon_max_retries"])       # get_splits mounts none itself
    servers = []

    def serve(status):
        server = _Server(status)
        servers.append(server)
        monkeypatch.setattr(ps, "_BASE_URL", server.url)
        return server

    yield serve
    for server in servers:
        server.close()
    monkeypatch.undo()                 # the default backoff again, before the remount
    ps._mounted_retries = None
    ps._mount_retry_adapter()


def _logged_line(records, prefix, *parts):
    """The one message starting with ``prefix``: key masked, ``parts`` kept."""
    lines = [r.getMessage() for r in records.records if r.getMessage().startswith(prefix)]
    assert len(lines) == 1, lines
    assert "apiKey=***" in lines[0]
    for part in ("127.0.0.1", *parts):
        assert part in lines[0], (part, lines[0])
    return lines[0]


def _urllib3_request_line_masked(records):
    """urllib3's DEBUG line for the request was captured, with the key masked."""
    return any(r.name == "urllib3.connectionpool" and "apiKey=***" in r.getMessage()
               for r in records.records)


def test_redact_api_key_masks_only_the_key():
    url = ("https://api.polygon.io/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31"
           "?apiKey=FAKEKEY578&adjusted=true")
    error = requests.exceptions.HTTPError(f"429 Client Error: Too Many Requests for url: {url}")
    assert redact_api_key(error) == (
        "429 Client Error: Too Many Requests for url: https://api.polygon.io"
        "/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31?apiKey=***&adjusted=true")
    # Last in the query string, then a space or a quote, as in urllib3's messages.
    assert (redact_api_key("url: /x?limit=1&apiKey=FAKEKEY578 (Caused by ResponseError())")
            == "url: /x?limit=1&apiKey=*** (Caused by ResponseError())")
    assert (redact_api_key("Incremented Retry for (url='/x?apiKey=FAKEKEY578'): Retry(total=1)")
            == "Incremented Retry for (url='/x?apiKey=***'): Retry(total=1)")
    assert redact_api_key("no key here") == "no key here"


POLYGON_READERS = [
    pytest.param(lambda: ps.get_price_data("AAA", "2023-01-01", "2023-12-31", CONFIG),
                 "Polygon HTTP ERROR on page 1 for 'AAA'",
                 "/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31", id="aggregates"),
    pytest.param(lambda: ps.get_last_n_bars("AAA", 5, CONFIG),
                 "Polygon HTTP ERROR for last N bars on 'AAA'",
                 "/v2/aggs/ticker/AAA/range/1/day/", id="last_n_bars"),
    pytest.param(lambda: ps.get_previous_close_data("AAA", CONFIG),
                 "Polygon HTTP ERROR for previous close on 'AAA'",
                 "/v2/aggs/ticker/AAA/prev", id="previous_close"),
    pytest.param(lambda: ps.get_splits("AAA", CONFIG),
                 "split history lookup failed for AAA",
                 "/v3/reference/splits", id="splits"),
]


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("fetch, prefix, path", POLYGON_READERS)
def test_polygon_reader_failure_logs_no_key(polygon, records, fetch, prefix, path, status):
    server = polygon(status)
    assert fetch() is None
    assert len(server.paths) == 3                     # 1 try + 2 retries
    _logged_line(records, prefix, path, f"too many {status} error responses")
    assert _urllib3_request_line_masked(records)
    assert FAKE_KEY not in records.text


def test_dropped_connection_retry_warning_logs_no_key(polygon, records):
    """urllib3's own WARNING for each retry, which main.py's run log keeps."""
    path = "/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31"
    server = polygon(DROP)
    assert ps.get_price_data("AAA", "2023-01-01", "2023-12-31", CONFIG) is None
    assert len(server.paths) == 3
    warnings = [r.getMessage() for r in records.records
                if r.name == "urllib3.connectionpool" and r.levelno == logging.WARNING]
    assert len(warnings) == 2, warnings
    for message in warnings:
        assert message.startswith("Retrying (") and f"{path}?apiKey=***&" in message
    _logged_line(records, "Polygon HTTP ERROR on page 1 for 'AAA'", path, "Connection aborted")
    assert FAKE_KEY not in records.text


def test_header_parse_warning_logs_no_key(polygon, records):
    """urllib3's WARNING for headers it cannot parse; the 200 itself has no bars."""
    path = "/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31"
    polygon(BAD_HEADERS)
    assert ps.get_price_data("AAA", "2023-01-01", "2023-12-31", CONFIG) is None
    warnings = [r.getMessage() for r in records.records
                if r.name == "urllib3.connection" and r.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith("Failed to parse headers (url=http://127.0.0.1:")
    assert f"{path}?apiKey=***&" in warnings[0]
    assert FAKE_KEY not in records.text


@pytest.mark.parametrize("status", STATUSES)
def test_futures_reader_failure_logs_no_key(monkeypatch, records, status):
    monkeypatch.setenv("POLYGON_API_KEY", FAKE_KEY)
    server = _Server(status)
    monkeypatch.setattr(fs, "_BASE", server.url + "/futures/v1")
    try:
        assert fs.get_price_data("ESM6", "2023-01-01", "2023-02-01", {"timeframe": "D"}) is None
    finally:
        server.close()
    kind = "Client" if status < 500 else "Server"
    _logged_line(records, "Polygon futures HTTP error for 'ESM6'",
                 "/futures/v1/aggs/ESM6", f"{status} {kind} Error")
    assert _urllib3_request_line_masked(records)
    assert FAKE_KEY not in records.text


@pytest.mark.parametrize("status", STATUSES + [REFUSED])
def test_delisting_lookup_logs_no_key(monkeypatch, records, status):
    """It reads the status code itself, so only a connection error carries the URL."""
    monkeypatch.setattr("helpers.aws_utils.get_secret", lambda name: FAKE_KEY)
    server = None if status == REFUSED else _Server(status)
    base = server.url if server else f"http://127.0.0.1:{_free_port()}"
    real_get = requests.get
    monkeypatch.setattr(requests, "get",
                        lambda url, **kwargs: real_get(url.replace("https://api.polygon.io", base),
                                                       **kwargs))
    try:
        assert survivorship._get_delisting_dates_polygon(["AAA"], {}) == {}
    finally:
        if server:
            server.close()
    if status == REFUSED:
        _logged_line(records, "Failed to fetch delisting date for AAA",
                     "/v3/reference/tickers/AAA", "Max retries exceeded")
    else:
        assert _urllib3_request_line_masked(records)
    assert FAKE_KEY not in records.text


def _load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(PROJECT_ROOT, "scripts", f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("status", STATUSES)
def test_build_merged_dataset_index_failure_logs_no_key(tmp_path, monkeypatch, records, status):
    from src.data.pipeline import paths, polygon_io
    bm = _load_script("build_merged_dataset")
    for name in ("POLYGON_RAW", "POLYGON_NORMALIZED", "POLYGON_PATCH", "MERGED", "AUDIT",
                 "LOGS", "METADATA"):
        monkeypatch.setattr(paths, name, str(tmp_path / name.lower()))
    monkeypatch.setattr(paths, "NORGATE_ROOT", str(tmp_path / "norgate"))  # no index history
    paths.ensure_dirs()
    (tmp_path / "metadata" / "symbol_classification.csv").write_text(
        "symbol,polygon_ticker,security_type,bucket\n", encoding="utf-8")
    server = _Server(status)
    monkeypatch.setattr(paths, "POLYGON_BASE", server.url)
    monkeypatch.setattr(paths, "POLYGON_API_KEY", FAKE_KEY)
    monkeypatch.setattr(polygon_io, "_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(polygon_io, "time",            # no 429 back-off sleeps
                        types.SimpleNamespace(time=time.time, sleep=lambda seconds: None))
    monkeypatch.setattr(bm, "REQUIRED_INDICES", ["SPX"])
    try:
        bm.build(skip_delisted=True, asof="2026-06-08", log=logging.getLogger("build_578"))
    finally:
        server.close()
    lines = [r.getMessage() for r in records.records
             if r.name == "build_578" and r.levelno == logging.WARNING]
    assert [line.split(":")[0] for line in lines] == ["index SPX failed",
                                                      "index SPX re-merge failed"]
    if status == 503:   # a 429 ends in polygon_io's own RuntimeError, which has no query string
        for line in lines:
            assert "apiKey=***" in line and "/v2/aggs/ticker/I:SPX/range/1/day/" in line
            assert "503 Server Error" in line
    assert FAKE_KEY not in records.text
