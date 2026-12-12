"""Loopback-only HTTP server for the synthetic SHIPCHECK fixture sites (Directive D).

Contract
* Binds only to an IPv4 loopback address (127.0.0.0/8); anything else raises ValueError. The server
  never opens an outbound connection and never reflects request data into a response.
* Routing is by Host header, port ignored, host lower-cased. For an absolute-form request-target
  (proxy style, "GET http://host:port/path") the target's authority wins over Host (RFC 9112 3.2.2):
      shop-broken.fixture.test   -> Fixture A
      shop-fixed.fixture.test    -> Fixture B
      demo-<token>.fixture.test  -> A or B per set_variant(token), default A; token = [a-z0-9]{6,32}
      cdn.fixture.test           -> /pixel.png and /app.js
      any other well-formed host -> 421 Misdirected Request
  A missing, repeated or malformed Host header -> 400 Bad Request.
* Only GET and HEAD are served. Every other method (POST, PUT, OPTIONS, CONNECT, ...) gets 405 with
  `Allow: GET, HEAD`, whatever the host.
* Every request that parses as HTTP is appended to the request log as (method, host, path) BEFORE it
  is answered, whatever its method, host or outcome, so tests can prove that SHIPCHECK never sent a
  POST (or never contacted a host). host = lower-cased name without port; path = without query.
* /slow waits `slow_delay_s` (default 20 s) on its own thread while other requests are served
  concurrently. stop() releases any waiting /slow request; its connection closes unanswered.
* Every response carries `Cache-Control: no-store` (a variant switch applies to the next request)
  and `X-Shipcheck-Fixture: A | B | cdn | none` marking it as synthetic.

CLI: python -m fixtures.server --port 8701  (prints the bound port on stdout; runs until Ctrl+C)
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import socketserver
import sys
import threading
from collections import deque
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple, Self
from urllib.parse import urlsplit

from fixtures.sites import (
    BANNER_TEXT,
    CDN_HOST,
    FIXTURE_DOMAIN,
    SHOP_BROKEN_HOST,
    SHOP_FIXED_HOST,
    SLOW_DELAY_S,
    VARIANTS,
    FixtureResponse,
    Site,
    Variant,
    demo_token_from_host,
    fixture_url,
    html_response,
    site_response,
    validate_token,
)

DEFAULT_CLI_PORT = 8701
REQUEST_LOG_LIMIT = 100_000  # oldest entries are dropped beyond this (bounded memory)
FIXTURE_HEADER = "X-Shipcheck-Fixture"
ALLOWED_METHODS = ("GET", "HEAD")
_MAX_DISCARD_BYTES = 64 * 1024
_HOST_HEADER_RE = re.compile(r"(\[[0-9a-f:.]{2,45}\]|[a-z0-9.-]{1,253})(?::[0-9]{0,5})?")

_BAD_HOST = html_response(
    400, "Bad request", "<h1>Bad request</h1>\n<p>Send exactly one valid Host header.</p>"
)
_MISDIRECTED = html_response(
    421,
    "Misdirected request",
    "<h1>Misdirected request</h1>\n"
    "<p>This server only serves the synthetic SHIPCHECK fixture hosts under fixture.test.</p>",
)
_METHOD_NOT_ALLOWED = html_response(
    405,
    "Method not allowed",
    "<h1>Method not allowed</h1>\n<p>Synthetic fixture sites answer only GET and HEAD requests.</p>",
    headers=(("Allow", ", ".join(ALLOWED_METHODS)),),
)


class LoggedRequest(NamedTuple):
    """One received request: method, lower-cased host without port (or the raw value if unusable),
    and path without query string. Compares equal to a plain (method, host, path) tuple."""

    method: str
    host: str
    path: str


class _Target(NamedTuple):
    hostname: str | None  # routable host name; None -> 400
    log_host: str
    path: str


def parse_host_header(value: str) -> str | None:
    """Lower-cased host name of a Host header value with any port removed; None if malformed."""
    if not value.isascii():
        return None
    match = _HOST_HEADER_RE.fullmatch(value.strip().lower())
    return match.group(1) if match else None


def _require_ipv4_loopback(host: str) -> str:
    try:
        is_loopback = ipaddress.IPv4Address(host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise ValueError(f"the fixture server binds only to an IPv4 loopback address, got {host!r}")
    return host


def _absolute_target(raw: str) -> _Target:
    try:
        parts = urlsplit(raw)
    except ValueError:
        return _Target(None, "", raw)
    hostname = parse_host_header(parts.netloc) if parts.scheme in ("http", "https") else None
    return _Target(hostname, hostname or parts.netloc.lower()[:255], parts.path or "/")


class _Handler(BaseHTTPRequestHandler):
    """Answers one request from the fixture tables. Never echoes request data into a response."""

    server: _FixtureHTTPServer
    server_version = "SHIPCHECK-Fixture/1.0"
    sys_version = ""
    timeout = 30  # seconds per socket operation: a stalled client cannot pin a thread forever
    error_content_type = "text/html; charset=utf-8"
    # Used only for errors raised by the stdlib parser itself (malformed request line or headers).
    error_message_format = (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        "<title>Error %(code)d | SHIPCHECK fixture</title></head><body>"
        f'<header><p class="fixture-banner">{BANNER_TEXT}</p></header>'
        "<main><h1>Error %(code)d</h1><p>%(message)s</p></main>"
        "<footer><p>Synthetic SHIPCHECK test fixture served only on 127.0.0.1.</p></footer>"
        "</body></html>\n"
    )

    def do_GET(self) -> None:
        self._serve(head=False)

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def __getattr__(self, name: str) -> Any:
        """Route every other `do_<METHOD>` lookup to the 405 handler (the stdlib would otherwise
        answer unknown methods 501 without them reaching the request log)."""
        if name.startswith("do_"):
            return self._reject_method
        raise AttributeError(name)

    def _serve(self, *, head: bool) -> None:
        fixture = self.server.fixture
        target = self._target()
        fixture._record(self.command, target.log_host, target.path)
        if target.hostname is None:
            self._send(_BAD_HOST, head=head, label="none")
            return
        site = fixture.site_for_host(target.hostname)
        if site is None:
            self._send(_MISDIRECTED, head=head, label="none")
            return
        response = site_response(site, target.path, self.server.server_port, slow_delay_s=fixture.slow_delay_s)
        if response.delay_s > 0 and fixture._stopping.wait(response.delay_s):
            self.close_connection = True  # the server is stopping: drop the connection unanswered
            return
        self._send(response, head=head, label=site)

    def _reject_method(self) -> None:
        target = self._target()
        self.server.fixture._record(self.command, target.log_host, target.path)
        self._discard_body()
        self._send(_METHOD_NOT_ALLOWED, head=False, label="none")

    def _target(self) -> _Target:
        raw = self.path
        if "://" in raw and not raw.startswith("/"):
            return _absolute_target(raw)
        path = raw.split("?", 1)[0].split("#", 1)[0] if raw.startswith("/") else raw
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            return _Target(None, ",".join(v.strip().lower() for v in values)[:255], path)
        hostname = parse_host_header(values[0])
        return _Target(hostname, hostname or values[0].strip().lower()[:255], path)

    def _discard_body(self) -> None:
        """Read a small request body so that closing the socket cannot reset the connection before
        the client reads the 405. Larger or unparseable bodies stay unread; the connection closes."""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return
        if 0 < length <= _MAX_DISCARD_BYTES:
            self.rfile.read(length)

    def _send(self, response: FixtureResponse, *, head: bool, label: str) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header(FIXTURE_HEADER, label)
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if not head:
            self.wfile.write(response.body)

    def log_message(self, format: str, *args: Any) -> None:
        if self.server.fixture.access_log:
            super().log_message(format, *args)


class _FixtureHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    # On Windows SO_REUSEADDR would let a second server bind a port that is already in use.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], fixture: FixtureServer) -> None:
        self.fixture = fixture
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        # Same as HTTPServer.server_bind minus its reverse-DNS socket.getfqdn() lookup.
        socketserver.TCPServer.server_bind(self)
        host, port = self.socket.getsockname()[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], ConnectionError | TimeoutError):
            return  # the client went away (e.g. a short-timeout client on /slow): not a server fault
        super().handle_error(request, client_address)


class FixtureServer:
    """Serve the synthetic fixture sites on an IPv4 loopback address from a daemon thread.

    start() -> bound port (RuntimeError if already running); stop() is idempotent and releases
    waiting /slow requests; base_port is the bound port while running. set_variant()/get_variant()
    choose Fixture A or B per demo token (default A). request_log() lists every received request,
    oldest first. reset() puts every demo token back to A and empties the log. Also a context
    manager: `with FixtureServer() as fx:` starts and stops it.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        slow_delay_s: float = SLOW_DELAY_S,
        access_log: bool = False,
    ) -> None:
        self._host = _require_ipv4_loopback(host)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError(f"port must be an int in 0..65535 (0 = any free port), got {port!r}")
        if not slow_delay_s >= 0:  # also rejects NaN
            raise ValueError(f"slow_delay_s must be >= 0, got {slow_delay_s!r}")
        self._port = port
        self.slow_delay_s = float(slow_delay_s)
        self.access_log = access_log
        self._lock = threading.Lock()
        self._variants: dict[str, Variant] = {}
        self._log: deque[LoggedRequest] = deque(maxlen=REQUEST_LOG_LIMIT)
        self._stopping = threading.Event()
        self._httpd: _FixtureHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------------------------

    def start(self) -> int:
        """Bind and start serving in a daemon thread; return the bound port."""
        with self._lock:
            if self._httpd is not None:
                raise RuntimeError("the fixture server is already running")
            self._stopping.clear()
            httpd = _FixtureHTTPServer((self._host, self._port), self)
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="shipcheck-fixture-server",
                daemon=True,
            )
            thread.start()
            self._httpd, self._thread = httpd, thread
            return httpd.server_port

    def stop(self) -> None:
        """Stop serving and close the listening socket. Idempotent."""
        with self._lock:
            httpd, thread = self._httpd, self._thread
            self._httpd, self._thread = None, None
        if httpd is None:
            return
        self._stopping.set()  # wake /slow handlers so they close their connections now
        httpd.shutdown()
        httpd.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    @property
    def host(self) -> str:
        """The loopback address the server binds to."""
        return self._host

    @property
    def base_port(self) -> int:
        """The bound TCP port while running; RuntimeError when not running."""
        httpd = self._httpd
        if httpd is None:
            raise RuntimeError("the fixture server is not running; call start() first")
        return httpd.server_port

    def url(self, host: str, path: str = "/") -> str:
        """fixture_url(host, base_port, path)."""
        return fixture_url(host, self.base_port, path)

    # -- demo variants -----------------------------------------------------------------------

    def set_variant(self, site_token: str, variant: Variant) -> None:
        """Serve Fixture `variant` ("A" or "B") on demo-<site_token>.fixture.test from the next request."""
        token = validate_token(site_token)
        if variant not in VARIANTS:
            raise ValueError(f"variant must be 'A' or 'B', got {variant!r}")
        with self._lock:
            self._variants[token] = variant

    def get_variant(self, site_token: str) -> Variant:
        """The variant served for `site_token`: the last set_variant() value, default "A"."""
        token = validate_token(site_token)
        with self._lock:
            return self._variants.get(token, "A")

    def site_for_host(self, host: str) -> Site | None:
        """The site served for a host name (no port; case-insensitive), or None (-> 421)."""
        if not host.isascii():
            return None
        name = host.lower()
        if name == SHOP_BROKEN_HOST:
            return "A"
        if name == SHOP_FIXED_HOST:
            return "B"
        if name == CDN_HOST:
            return "cdn"
        token = demo_token_from_host(name)
        return self.get_variant(token) if token is not None else None

    # -- request log -------------------------------------------------------------------------

    def request_log(self) -> list[LoggedRequest]:
        """A copy of every received request (any method, any host), oldest first."""
        with self._lock:
            return list(self._log)

    def clear_request_log(self) -> None:
        with self._lock:
            self._log.clear()

    def reset(self) -> None:
        """Deterministic reset: every demo token back to Fixture A and an empty request log."""
        with self._lock:
            self._variants.clear()
            self._log.clear()

    def _record(self, method: str, host: str, path: str) -> None:
        entry = LoggedRequest(method, host, path)
        with self._lock:
            self._log.append(entry)


# ----------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------


def _port_arg(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {text!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be in 0..65535 (0 = any free port)")
    return port


def main(argv: Sequence[str] | None = None, *, stop: threading.Event | None = None) -> int:
    """Serve on 127.0.0.1 until Ctrl+C (or until `stop` is set). Prints the bound port on stdout.

    Returns 0 after a clean stop, 1 if the port cannot be bound.
    """
    parser = argparse.ArgumentParser(
        prog="python -m fixtures.server",
        description="Serve the synthetic SHIPCHECK fixture sites on 127.0.0.1 (Host-header routed).",
    )
    parser.add_argument(
        "--port", type=_port_arg, default=DEFAULT_CLI_PORT, help="TCP port; 0 = any free port (default: %(default)s)"
    )
    parser.add_argument("--quiet", action="store_true", help="do not print one access-log line per request")
    args = parser.parse_args(argv)
    server = FixtureServer(port=args.port, access_log=not args.quiet)
    try:
        port = server.start()
    except OSError as exc:
        print(f"cannot listen on 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
        return 1
    print(port, flush=True)
    print(
        f"SHIPCHECK fixture server (synthetic test sites) on http://127.0.0.1:{port}\n"
        f"  Host-routed: {SHOP_BROKEN_HOST} (A), {SHOP_FIXED_HOST} (B), "
        f"demo-<token>.{FIXTURE_DOMAIN} (A/B), {CDN_HOST}\n"
        "  Press Ctrl+C to stop.",
        file=sys.stderr,
        flush=True,
    )
    stop_event = stop if stop is not None else threading.Event()
    try:
        while not stop_event.wait(0.5):  # short waits keep Ctrl+C responsive on Windows
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
