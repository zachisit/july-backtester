# tests/test_api_key_redaction_578.py
"""
#578: a failed Polygon request never writes the API key to a log line.

Each reader is made to fail for real. A scripted HTTP server on 127.0.0.1 (no
external network) answers 429 or 503, drops the connection, or sends headers
urllib3 cannot parse, and the request goes through the real requests/urllib3
stack, so the exception text is the one a live run logs. Every record from
every logger, DEBUG and up, is captured and searched for the fake key.

services/polygon_service.py, helpers/survivorship.py and
scripts/fetch_fx_minute.py each install urllib3's filter. This process imports
services and helpers.survivorship, so a call missing from one of them is hidden
by the other. The last tests run a program in a new interpreter that imports
only one of the three.
"""
import importlib.util
import logging
import os
import socket
import subprocess
import sys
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


# Programs that import one module which calls Polygon itself (elajeff on #621),
# and a backtest's fetcher. The last two arguments are the URLs of a server with
# malformed headers and of one that answers a normal 200.
_FX_PROGRAM = """
from scripts import fetch_fx_minute
from scripts.fetch_fx_minute import load_pair
cache_dir, *bases = sys.argv[1:]
for base in bases:
    fetch_fx_minute.BASE = base
    assert load_pair("C:EURUSD", 2024, 2024, cache_dir).empty
"""
_DELISTING_PROGRAM = """
import requests
from helpers.survivorship import get_delisting_dates
real_get = requests.get
for base in sys.argv[1:]:
    requests.get = lambda url, base=base, **kwargs: real_get(
        url.replace("https://api.polygon.io", base), **kwargs)
    assert get_delisting_dates(["AAA"], "polygon", {}) == {}
"""
_SERVICES_PROGRAM = """
from config import CONFIG
from services import get_data_service, polygon_service
CONFIG["data_provider"] = "polygon"
polygon_service.get_cached_data = polygon_service.set_cached_data = lambda *args: None
fetch = get_data_service()
for base in sys.argv[1:]:
    polygon_service._BASE_URL = base
    assert fetch("AAA", "2023-01-01", "2023-12-31", {"timeframe": "D"}) is None
"""
LOGGING_SETUPS = pytest.mark.parametrize(
    "setup", ["logging.basicConfig()", "logging.basicConfig(level=logging.DEBUG)"],
    ids=["basicConfig", "basicConfig_DEBUG"])


def _run_fresh(setup, program, absent, *args):
    """Everything ``program`` prints, run in a new interpreter with logging set
    up by ``setup`` and the fake key, against a malformed and a normal 200.
    None of the modules in ``absent`` may be imported, so the filter can only
    come from the module under test."""
    bad, ok = _Server(BAD_HEADERS), _Server(200)
    code = (f"import logging, sys\n{setup}\n{program}\n"
            f"imported = [name for name in {absent!r} if name in sys.modules]\n"
            "assert not imported, imported\n")
    try:
        out = subprocess.run([sys.executable, "-c", code, *args, bad.url, ok.url],
                             cwd=PROJECT_ROOT, capture_output=True, text=True,
                             encoding="utf-8", errors="replace",
                             env={**os.environ, "POLYGON_API_KEY": FAKE_KEY}, timeout=300)
    finally:
        bad.close()
        ok.close()
    assert out.returncode == 0, out.stderr
    assert [FAKE_KEY in path for path in bad.paths + ok.paths] == [True, True]  # key sent
    return out.stdout + out.stderr


def _assert_urls_masked(output, path, debug):
    """Every line that logs the request URL with its query string masks the key:
    urllib3's warning for the malformed headers and, at DEBUG, its line for each
    of the two requests."""
    lines = [line for line in output.splitlines() if f"{path}?" in line]
    warnings = [line for line in lines
                if line.startswith("WARNING:urllib3.connection:Failed to parse headers")]
    requests_logged = [line for line in lines if line.startswith("DEBUG:urllib3.connectionpool:")]
    count = 2 if debug else 0
    assert (len(warnings), len(requests_logged), len(lines)) == (1, count, 1 + count), lines
    for line in lines:
        assert f"{path}?apiKey=***" in line, line
    assert FAKE_KEY not in output


@LOGGING_SETUPS
def test_fx_script_without_services_logs_no_key(tmp_path, setup):
    """load_pair(), imported as scripts/fetch_fx_minute.py's docstring says."""
    output = _run_fresh(setup, _FX_PROGRAM, ("services", "helpers.survivorship"), str(tmp_path))
    _assert_urls_masked(output, "/v2/aggs/ticker/C:EURUSD/range/1/minute/2024-01-01/2024-12-31",
                        debug="DEBUG" in setup)


@LOGGING_SETUPS
def test_delisting_lookup_without_services_logs_no_key(setup):
    """get_delisting_dates(..., "polygon", ...) from helpers/survivorship.py."""
    output = _run_fresh(setup, _DELISTING_PROGRAM, ("services", "scripts.fetch_fx_minute"))
    _assert_urls_masked(output, "/v3/reference/tickers/AAA", debug="DEBUG" in setup)


@LOGGING_SETUPS
def test_backtest_fetcher_logs_no_key(setup):
    """main.py's fetcher, get_data_service(). A backtest imports
    helpers.survivorship only when include_delisted is on, so the filter comes
    from services/polygon_service.py's own call."""
    output = _run_fresh(setup, _SERVICES_PROGRAM,
                        ("helpers.survivorship", "scripts.fetch_fx_minute"))
    _assert_urls_masked(output, "/v2/aggs/ticker/AAA/range/1/day/2023-01-01/2023-12-31",
                        debug="DEBUG" in setup)
