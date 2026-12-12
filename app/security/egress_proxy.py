"""Egress proxy: the ONLY network path for the isolated browser (Directive F, fail closed).

Chromium is launched with ``--proxy-server=http://127.0.0.1:<port>`` and
``--proxy-bypass-list=<-loopback>`` so every request, loopback included, reaches this proxy. The
proxy decides each request, records one :class:`~app.domain.models.EgressDecision` per decision
and forwards nothing it has not approved.

Decision rules
--------------
``CONNECT host:port`` (event kind ``connect``; decisions taken on DNS answers use kind ``dns``):
  * the host (normalised) must be in ``navigation_hosts | subresource_hosts`` and must not be an
    IP literal, else HOST_NOT_APPROVED. Unapproved hosts are never resolved.
  * LIVE: port must be 443 (BAD_PORT). The host is resolved exactly once per tunnel; failure or an
    empty answer -> DNS_FAILED; if ANY answer is not a public address -> PRIVATE_ADDRESS. The
    tunnel connects to the FIRST validated address and never resolves again (DNS pinning).
  * FIXTURE: the host must also be mapped (a ``fixture_map`` key, or the demo pattern) else
    HOST_NOT_APPROVED; the port must equal the mapped port (BAD_PORT); the proxy connects to the
    mapped (ip, port) without DNS.
Absolute-form plain HTTP (``GET http://host:port/path HTTP/1.1``, event kind ``http``):
  * LIVE: always 403 SCHEME (LIVE traffic is HTTPS through CONNECT only).
  * FIXTURE: ``http://`` only (SCHEME); host approved AND mapped (HOST_NOT_APPROVED); port equal to
    the mapped port (BAD_PORT); GET or HEAD only (405 METHOD); no request body (400 BAD_REQUEST).
    Forwarded in origin-form with ``Connection: close`` and hop-by-hop headers removed; the
    response is streamed back with ``Connection: close``.
Caps: every request received counts towards ``max_requests`` (REQUEST_CAP; only the first
over-cap request is recorded as an event, later ones are only counted, so the event log stays
bounded). Every relayed byte, both directions, counts towards ``max_bytes`` (BYTE_CAP: the
tunnel or stream is cut and later requests are refused). Malformed input -> 400 BAD_REQUEST.
Blocked requests receive a short ``403`` (400/405 where noted) with the body
``blocked by FIXVERI egress policy``. Events record host names only: never paths, query strings
or raw request text.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import ipaddress
import logging
import math
import re
import socket
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from app.domain.models import EgressDecision, RunMode
from app.security.urlpolicy import (
    DEMO_HOST_RE,
    PolicyViolation,
    is_ip_literal,
    is_public_ip,
    normalize_host,
)

logger = logging.getLogger(__name__)

Kind = Literal["connect", "http", "dns"]
# host -> IP strings; may be sync or async. Called at most once per tunnel.
Resolver = Callable[[str], Sequence[str] | Awaitable[Sequence[str]]]
# (validated ip, port) -> open stream pair. Test seam; the default opens a TCP connection.
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

# EgressDecision.reason values.
ALLOWED = "ALLOWED"
HOST_NOT_APPROVED = "HOST_NOT_APPROVED"
PRIVATE_ADDRESS = "PRIVATE_ADDRESS"
BAD_PORT = "BAD_PORT"
SCHEME = "SCHEME"
METHOD = "METHOD"
DNS_FAILED = "DNS_FAILED"
REQUEST_CAP = "REQUEST_CAP"
BYTE_CAP = "BYTE_CAP"
BAD_REQUEST = "BAD_REQUEST"

BLOCKED_BODY = b"blocked by FIXVERI egress policy"
DEMO_FIXTURE_KEY = "*.fixture.test"  # fixture_map key used for demo-[a-z0-9]{6,32}.fixture.test
LIVE_PORT = 443

_MAX_HEAD_BYTES = 64 * 1024
_MAX_HEADERS = 128
_MAX_TARGET_CHARS = 8192
_MAX_DNS_ANSWERS = 64
_CHUNK_BYTES = 64 * 1024
_HEAD_TIMEOUT_S = 15.0
_UPSTREAM_HEAD_TIMEOUT_S = 30.0
_UPSTREAM_IDLE_TIMEOUT_S = 30.0
_WRITE_TIMEOUT_S = 10.0
_HALF_CLOSE_GRACE_S = 5.0
_LINGER_S = 1.0
_LINGER_MAX_BYTES = 1024 * 1024
_STOP_TIMEOUT_S = 5.0
_THREAD_TIMEOUT_S = 10.0

_TOKEN_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_VERSION_RE = re.compile(r"HTTP/1\.[01]")
_STATUS_LINE_RE = re.compile(r"HTTP/1\.[01] [0-9]{3}(?: [^\r\n]*)?")
_ABSOLUTE_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*)://")
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authorization",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)
_STATUS_TEXT = {400: "Bad Request", 403: "Forbidden", 405: "Method Not Allowed", 502: "Bad Gateway"}
_BAD_GATEWAY_BODY = b"FIXVERI egress proxy could not reach the approved destination"


# ----------------------------------------------------------------------------------------------
# Policy
# ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EgressPolicy:
    """Immutable per-job egress policy.

    Construction normalises every host with ``normalize_host`` and fails loudly (ValueError /
    TypeError) on invalid configuration: invalid host names, IP literals used as hosts, fixture
    targets that are not IP literals or that are PUBLIC addresses (FIXTURE mode must never reach
    the internet), invalid ports, negative caps or a non-positive timeout.
    """

    mode: RunMode
    navigation_hosts: frozenset[str]  # target host + approved CTA destination hosts
    subresource_hosts: frozenset[str] = frozenset()  # owner-approved third-party hosts
    fixture_map: Mapping[str, tuple[str, int]] = field(default_factory=dict)  # host -> (ip, port)
    demo_host_pattern: bool = False
    max_requests: int = 200
    max_bytes: int = 20_000_000
    connect_timeout_s: float = 10

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", RunMode(self.mode))
        object.__setattr__(
            self, "navigation_hosts", _policy_hosts(self.navigation_hosts, "navigation_hosts")
        )
        object.__setattr__(
            self, "subresource_hosts", _policy_hosts(self.subresource_hosts, "subresource_hosts")
        )
        object.__setattr__(self, "fixture_map", _freeze_fixture_map(self.fixture_map))
        if not isinstance(self.demo_host_pattern, bool):
            raise TypeError("demo_host_pattern must be a bool")
        for name in ("max_requests", "max_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative int")
        timeout = self.connect_timeout_s
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("connect_timeout_s must be a positive finite number")

    def __hash__(self) -> int:
        # The read-only fixture_map proxy is not hashable itself; hash an ordered snapshot.
        return hash(
            (
                self.mode,
                self.navigation_hosts,
                self.subresource_hosts,
                tuple(sorted(self.fixture_map.items())),
                self.demo_host_pattern,
                self.max_requests,
                self.max_bytes,
                self.connect_timeout_s,
            )
        )


def _policy_host(host: object, field_name: str) -> str:
    if not isinstance(host, str):
        raise TypeError(f"{field_name} must contain host name strings")
    try:
        normalized = normalize_host(host)
    except PolicyViolation as exc:
        raise ValueError(f"{field_name} contains an invalid host name ({exc.detail})") from exc
    if is_ip_literal(normalized):
        raise ValueError(f"{field_name} must contain host names, not IP addresses")
    return normalized


def _policy_hosts(hosts: Iterable[str], field_name: str) -> frozenset[str]:
    if isinstance(hosts, str | bytes) or not isinstance(hosts, Iterable):
        raise TypeError(f"{field_name} must be a collection of host names")
    return frozenset(_policy_host(host, field_name) for host in hosts)


def _canonical_ip(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _is_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535


def _freeze_fixture_map(mapping: Mapping[str, tuple[str, int]]) -> Mapping[str, tuple[str, int]]:
    if not isinstance(mapping, Mapping):
        raise TypeError("fixture_map must be a mapping of host -> (ip, port)")
    frozen: dict[str, tuple[str, int]] = {}
    for raw_key, target in mapping.items():
        if not isinstance(raw_key, str):
            raise TypeError("fixture_map keys must be host names")
        if raw_key.lower() == DEMO_FIXTURE_KEY:
            key = DEMO_FIXTURE_KEY
        else:
            key = _policy_host(raw_key, "fixture_map")
        if not isinstance(target, tuple | list) or len(target) != 2:
            raise ValueError(f"fixture_map[{key!r}] must be an (ip, port) pair")
        ip_text, port = target
        address = _canonical_ip(ip_text)
        if address is None:
            raise ValueError(f"fixture_map[{key!r}] must target an IP literal")
        if is_public_ip(address):
            raise ValueError(
                f"fixture_map[{key!r}] targets a public address; FIXTURE mode never reaches the internet"
            )
        if not _is_port(port):
            raise ValueError(f"fixture_map[{key!r}] port must be an int in 1..65535")
        frozen[key] = (address, port)
    return MappingProxyType(frozen)


def _require_loopback(bind_host: object) -> None:
    try:
        address = ipaddress.ip_address(bind_host)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ValueError("bind_host must be a loopback IP address such as 127.0.0.1") from exc
    if not address.is_loopback:
        raise ValueError("bind_host must be a loopback IP address; the proxy is never exposed to a network")


# ----------------------------------------------------------------------------------------------
# Request parsing (pure functions; None means "malformed")
# ----------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Request:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _Verdict:
    reason: str
    kind: Kind
    upstream: tuple[str, int] | None = None  # set only when allowed


class _CapFlag:
    __slots__ = ("hit",)

    def __init__(self) -> None:
        self.hit = False


def _parse_head(head: bytes) -> _Request | None:
    """Parse an HTTP/1.x request head ending in CRLFCRLF. Strict: no obs-fold, no bare CR/LF."""
    if not head.endswith(b"\r\n\r\n"):
        return None
    lines = head[:-4].decode("latin-1").split("\r\n")
    request_line = lines[0].split(" ")
    if len(request_line) != 3:
        return None
    method, target, version = request_line
    if not _TOKEN_RE.fullmatch(method) or not _VERSION_RE.fullmatch(version):
        return None
    if not target or len(target) > _MAX_TARGET_CHARS:
        return None
    if any(not 0x21 <= ord(ch) <= 0x7E for ch in target):
        return None
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or not _TOKEN_RE.fullmatch(name):
            return None
        value = value.strip(" \t")
        if any((ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F for ch in value):
            return None
        headers.append((name, value))
    if len(headers) > _MAX_HEADERS:
        return None
    return _Request(method, target, tuple(headers))


def _parse_port_text(text: str) -> int | None:
    if not (text.isascii() and text.isdigit()) or len(text) > 5:
        return None
    value = int(text)
    return value if 1 <= value <= 65535 else None


def _split_host_port(authority: str, default_port: int | None) -> tuple[str, int] | None:
    """Split ``host[:port]`` / ``[v6][:port]``; the host is normalised. None when malformed."""
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            return None
        rest = authority[close + 1 :]
        try:
            host = str(ipaddress.IPv6Address(authority[1:close]))
        except ValueError:
            return None
    else:
        raw_host, colon, port_text = authority.partition(":")
        rest = colon + port_text
        try:
            host = normalize_host(raw_host)
        except PolicyViolation:
            return None
    if rest == "":
        return None if default_port is None else (host, default_port)
    if not rest.startswith(":"):
        return None
    port = _parse_port_text(rest[1:])
    return None if port is None else (host, port)


def _parse_connect_target(target: str) -> tuple[str, int] | None:
    return _split_host_port(target, default_port=None)


def _parse_absolute_target(target: str) -> tuple[str, str, int, str] | None:
    """``scheme://host[:port]/path?query`` -> (scheme, host, port, origin-form). None if malformed."""
    match = _ABSOLUTE_RE.match(target)
    if match is None:
        return None
    scheme = match.group(1).lower()
    rest = target[match.end() :].split("#", 1)[0]
    cut = len(rest)
    for separator in "/?":
        index = rest.find(separator)
        if index != -1:
            cut = min(cut, index)
    authority, origin_form = rest[:cut], rest[cut:]
    if not authority or "@" in authority:
        return None
    default_port = {"http": 80, "https": 443}.get(scheme, 0)
    host_port = _split_host_port(authority, default_port)
    if host_port is None:
        return None
    if not origin_form.startswith("/"):
        origin_form = "/" + origin_form
    return scheme, host_port[0], host_port[1], origin_form


def _describe_target(request: _Request | None) -> tuple[str, int]:
    """Best-effort (host, port) for an event; never includes a path or query."""
    if request is None:
        return "", 0
    if request.method == "CONNECT":
        parsed = _parse_connect_target(request.target)
        return parsed if parsed is not None else ("", 0)
    absolute = _parse_absolute_target(request.target)
    return (absolute[1], absolute[2]) if absolute is not None else ("", 0)


def _has_body(headers: Sequence[tuple[str, str]]) -> bool:
    for name, value in headers:
        lowered = name.lower()
        if lowered == "transfer-encoding" or (lowered == "content-length" and value != "0"):
            return True
    return False


def _build_upstream_head(request: _Request, host: str, port: int, origin_form: str) -> bytes:
    connection_tokens = {
        token.strip().lower()
        for name, value in request.headers
        if name.lower() == "connection"
        for token in value.split(",")
    }
    host_header = host if port == 80 else f"{host}:{port}"
    lines = [f"{request.method} {origin_form} HTTP/1.1", f"Host: {host_header}"]
    for name, value in request.headers:
        lowered = name.lower()
        if lowered in _HOP_BY_HOP or lowered in connection_tokens:
            continue
        lines.append(f"{name}: {value}")
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _rewrite_response_head(head: bytes) -> bytes | None:
    """Force ``Connection: close`` on an upstream response head. None if it is not HTTP/1.x."""
    lines = head[:-4].decode("latin-1").split("\r\n")
    if not _STATUS_LINE_RE.fullmatch(lines[0]):
        return None
    kept = [lines[0]]
    for line in lines[1:]:
        name, colon, _ = line.partition(":")
        if not colon or not _TOKEN_RE.fullmatch(name):
            return None
        if name.lower() in {"connection", "keep-alive", "proxy-connection"}:
            continue
        kept.append(line)
    kept.append("Connection: close")
    return ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


# ----------------------------------------------------------------------------------------------
# I/O helpers
# ----------------------------------------------------------------------------------------------


async def _default_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses: list[str] = []
    for family, _type, _proto, _canonname, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = str(sockaddr[0])
        if family == socket.AF_INET6 and len(sockaddr) >= 4 and sockaddr[3]:
            ip = f"{ip.split('%', 1)[0]}%{sockaddr[3]}"  # keep the zone so it is classified non-public
        if ip not in addresses:
            addresses.append(ip)
    return addresses


async def _default_connector(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    # ``ip`` is always a canonical IP literal, so this performs no DNS lookup.
    return await asyncio.open_connection(ip, port, limit=_CHUNK_BYTES)


async def _respond(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes,
    *,
    extra_headers: Sequence[str] = (),
    head_only: bool = False,
) -> None:
    lines = [
        f"HTTP/1.1 {status} {_STATUS_TEXT[status]}",
        "Content-Type: text/plain; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Connection: close",
        *extra_headers,
    ]
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + (b"" if head_only else body)
    with contextlib.suppress(OSError, RuntimeError, TimeoutError):
        writer.write(payload)
        await asyncio.wait_for(writer.drain(), timeout=_WRITE_TIMEOUT_S)


def _abort(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError, RuntimeError):
        writer.transport.abort()


async def _close(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError, RuntimeError):
        writer.close()
    with contextlib.suppress(OSError, RuntimeError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), timeout=2.0)


async def _linger_close(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Send FIN, discard whatever the client still sends (bounded in time and bytes), then close.

    Closing a socket that has unread input makes the OS send a TCP reset, which can destroy a
    response the client has not read yet (e.g. a 405 for a POST with a body). Nothing read here is
    ever forwarded.
    """
    try:
        with contextlib.suppress(OSError, RuntimeError):
            if writer.can_write_eof() and not writer.is_closing():
                writer.write_eof()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LINGER_S
        discarded = 0
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            while discarded < _LINGER_MAX_BYTES:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                chunk = await asyncio.wait_for(reader.read(_CHUNK_BYTES), timeout=remaining)
                if not chunk:
                    break
                discarded += len(chunk)
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            writer.close()  # also runs when the handler is cancelled by stop()
    await _close(writer)


def _default_status(reason: str) -> int:
    if reason == BAD_REQUEST:
        return 400
    if reason == METHOD:
        return 405
    return 403


# ----------------------------------------------------------------------------------------------
# The proxy
# ----------------------------------------------------------------------------------------------


class EgressProxy:
    """Asyncio HTTP forward proxy that enforces an :class:`EgressPolicy` (see module docstring).

    ``resolver``: injectable sync or async callable ``host -> list[str]`` of IP addresses (default:
    ``loop.getaddrinfo``); it is called at most once per CONNECT and only for approved hosts.
    ``connector``: injectable async callable ``(ip, port) -> (reader, writer)`` that is only ever
    called with a validated, canonical IP literal (default: ``asyncio.open_connection``).
    ``bind_host`` must be a loopback IP address. A proxy instance serves one job: start() once,
    stop() any number of times.
    """

    def __init__(
        self,
        policy: EgressPolicy,
        *,
        resolver: Resolver | None = None,
        connector: Connector | None = None,
        bind_host: str = "127.0.0.1",
    ) -> None:
        if not isinstance(policy, EgressPolicy):
            raise TypeError("policy must be an EgressPolicy")
        _require_loopback(bind_host)
        self._policy = policy
        self._resolver: Resolver = resolver if resolver is not None else _default_resolver
        self._connector: Connector = connector if connector is not None else _default_connector
        self._bind_host = bind_host
        self._approved = policy.navigation_hosts | policy.subresource_hosts
        self._lock = threading.Lock()
        self._events: list[EgressDecision] = []
        self._requests = 0
        self._blocked = 0
        self._bytes = 0
        self._byte_cap_hit = False
        self._request_cap_recorded = False
        self._server: asyncio.Server | None = None
        self._address: tuple[str, int] | None = None
        self._state: Literal["new", "running", "stopped"] = "new"
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    # -- lifecycle ---------------------------------------------------------------------------

    @property
    def policy(self) -> EgressPolicy:
        return self._policy

    @property
    def address(self) -> tuple[str, int] | None:
        """(host, port) the proxy listens on, once started."""
        return self._address

    async def start(self) -> tuple[str, int]:
        """Bind an ephemeral port on ``bind_host`` and start serving. Returns (host, port)."""
        if self._state != "new":
            raise RuntimeError("an EgressProxy can only be started once")
        server = await asyncio.start_server(
            self._on_client, host=self._bind_host, port=0, limit=_MAX_HEAD_BYTES
        )
        sockname = server.sockets[0].getsockname()
        self._server = server
        self._address = (str(sockname[0]), int(sockname[1]))
        self._state = "running"
        return self._address

    async def stop(self) -> None:
        """Stop accepting, abort every client connection and upstream tunnel, wait for handlers."""
        if self._state != "running":
            self._state = "stopped"
            return
        self._state = "stopped"
        server = self._server
        if server is not None:
            server.close()
        for writer in list(self._writers):
            _abort(writer)
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_STOP_TIMEOUT_S)
        if server is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(server.wait_closed(), timeout=_STOP_TIMEOUT_S)

    async def __aenter__(self) -> EgressProxy:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    # -- observations (thread-safe) ----------------------------------------------------------

    def events(self) -> list[EgressDecision]:
        """Copy of the decision log, in decision order."""
        with self._lock:
            return list(self._events)

    def blocked_count(self) -> int:
        """Number of blocked decisions, including over-cap requests not individually logged."""
        with self._lock:
            return self._blocked

    def request_count(self) -> int:
        """Number of requests received (allowed, blocked and malformed)."""
        with self._lock:
            return self._requests

    def bytes_relayed(self) -> int:
        """Bytes relayed in both directions so far (never above ``max_bytes``)."""
        with self._lock:
            return self._bytes

    # -- bookkeeping -------------------------------------------------------------------------

    def _record(self, host: str, port: int, allowed: bool, reason: str, kind: Kind) -> None:
        decision = EgressDecision(host=host, port=port, allowed=allowed, reason=reason, kind=kind)
        with self._lock:
            self._events.append(decision)
            if not allowed:
                self._blocked += 1

    def _admit_request(self) -> bool:
        with self._lock:
            self._requests += 1
            return self._requests <= self._policy.max_requests

    def _record_request_cap(self, host: str, port: int, kind: Kind) -> None:
        with self._lock:
            self._blocked += 1
            if self._request_cap_recorded:
                return
            self._request_cap_recorded = True
            self._events.append(
                EgressDecision(host=host, port=port, allowed=False, reason=REQUEST_CAP, kind=kind)
            )

    def _consume_bytes(self, count: int) -> bool:
        """Account ``count`` relayed bytes; False (and the cap latches) if that exceeds max_bytes."""
        with self._lock:
            if self._byte_cap_hit or self._bytes + count > self._policy.max_bytes:
                self._byte_cap_hit = True
                return False
            self._bytes += count
            return True

    def _byte_cap_reached(self) -> bool:
        with self._lock:
            return self._byte_cap_hit

    # -- connection handling -----------------------------------------------------------------

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if self._state != "running" or task is None:
            _abort(writer)
            return
        self._tasks.add(task)
        self._writers.add(writer)
        try:
            await self._serve(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never let one connection take the proxy down; it is closed below and nothing more
            # is forwarded for it.
            logger.exception("egress proxy: unexpected error while handling a client")
        finally:
            try:
                await _linger_close(reader, writer)
            finally:
                # Tracked until closed, so stop() can still abort a connection that is lingering.
                self._writers.discard(writer)
                self._tasks.discard(task)

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes | None:
        """Request head (ending CRLFCRLF); b'' if malformed/oversized; None if nothing arrived."""
        try:
            return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=_HEAD_TIMEOUT_S)
        except asyncio.IncompleteReadError as exc:
            return b"" if exc.partial else None
        except asyncio.LimitOverrunError:
            return b""
        except (TimeoutError, OSError):
            return None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await self._read_head(reader)
        if head is None:
            return  # idle or vanished connection: no request, no decision
        request = _parse_head(head)
        kind: Kind = "connect" if request is not None and request.method == "CONNECT" else "http"
        head_only = request is not None and request.method == "HEAD"
        if not self._admit_request():
            host, port = _describe_target(request)
            self._record_request_cap(host, port, kind)
            await _respond(writer, 403, BLOCKED_BODY, extra_headers=_reason_header(REQUEST_CAP), head_only=head_only)
            return
        if self._byte_cap_reached():
            host, port = _describe_target(request)
            await self._block(writer, host, port, BYTE_CAP, kind, head_only=head_only)
            return
        if request is None:
            await self._block(writer, "", 0, BAD_REQUEST, "http")
            return
        if request.method == "CONNECT":
            await self._handle_connect(request, reader, writer)
        else:
            await self._handle_http(request, writer)

    async def _block(
        self,
        writer: asyncio.StreamWriter,
        host: str,
        port: int,
        reason: str,
        kind: Kind,
        *,
        head_only: bool = False,
    ) -> None:
        self._record(host, port, False, reason, kind)
        status = _default_status(reason)
        extra = list(_reason_header(reason))
        if status == 405:
            extra.append("Allow: GET, HEAD")
        await _respond(writer, status, BLOCKED_BODY, extra_headers=extra, head_only=head_only)

    # -- policy decisions --------------------------------------------------------------------

    def _fixture_target(self, host: str) -> tuple[str, int] | None:
        fixture_map = self._policy.fixture_map
        if host in fixture_map:
            return fixture_map[host]
        if self._policy.demo_host_pattern and DEMO_HOST_RE.fullmatch(host):
            return fixture_map.get(DEMO_FIXTURE_KEY)
        return None

    async def _decide_connect(self, host: str, port: int) -> _Verdict:
        if host not in self._approved or is_ip_literal(host):
            return _Verdict(HOST_NOT_APPROVED, "connect")
        if self._policy.mode is RunMode.FIXTURE:
            mapped = self._fixture_target(host)
            if mapped is None:
                return _Verdict(HOST_NOT_APPROVED, "connect")
            if port != mapped[1]:
                return _Verdict(BAD_PORT, "connect")
            return _Verdict(ALLOWED, "connect", mapped)
        if port != LIVE_PORT:
            return _Verdict(BAD_PORT, "connect")
        addresses = await self._resolve(host)
        if not addresses:
            return _Verdict(DNS_FAILED, "dns")
        if not all(is_public_ip(address) for address in addresses):
            return _Verdict(PRIVATE_ADDRESS, "dns")
        return _Verdict(ALLOWED, "connect", (addresses[0], port))  # pinned: first validated address

    async def _resolve(self, host: str) -> list[str]:
        """Resolve once. Returns canonical IP strings, or [] on any failure or unusable answer."""
        try:
            answer = self._resolver(host)
            if inspect.isawaitable(answer):
                answer = await asyncio.wait_for(answer, timeout=self._policy.connect_timeout_s)
        except Exception:  # noqa: BLE001 - injectable resolver: every failure fails closed (DNS_FAILED)
            logger.debug("egress proxy: resolution failed for %s", host, exc_info=True)
            return []
        if isinstance(answer, str | bytes) or not isinstance(answer, Sequence):
            return []
        if len(answer) > _MAX_DNS_ANSWERS:
            return []
        addresses: list[str] = []
        for item in answer:
            address = _canonical_ip(item)
            if address is None:
                return []
            if address not in addresses:
                addresses.append(address)
        return addresses

    async def _open_upstream(
        self, ip: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        try:
            reader, writer = await asyncio.wait_for(
                self._connector(ip, port), timeout=self._policy.connect_timeout_s
            )
        except Exception:  # noqa: BLE001 - any connector failure fails closed (502)
            logger.debug("egress proxy: upstream connect to %s:%s failed", ip, port, exc_info=True)
            return None
        return reader, writer

    # -- CONNECT -----------------------------------------------------------------------------

    async def _handle_connect(
        self, request: _Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        target = _parse_connect_target(request.target)
        if target is None:
            await self._block(writer, "", 0, BAD_REQUEST, "connect")
            return
        host, port = target
        verdict = await self._decide_connect(host, port)
        if verdict.upstream is None:
            await self._block(writer, host, port, verdict.reason, verdict.kind)
            return
        self._record(host, port, True, ALLOWED, "connect")
        upstream = await self._open_upstream(*verdict.upstream)
        if upstream is None:
            await _respond(writer, 502, _BAD_GATEWAY_BODY)
            return
        up_reader, up_writer = upstream
        self._writers.add(up_writer)
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await asyncio.wait_for(writer.drain(), timeout=_WRITE_TIMEOUT_S)
            if await self._splice(reader, writer, up_reader, up_writer):
                self._record(host, port, False, BYTE_CAP, "connect")
        except (OSError, RuntimeError, TimeoutError):
            return
        finally:
            self._writers.discard(up_writer)
            _abort(up_writer)

    async def _splice(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> bool:
        """Relay both directions until they finish. True if the byte cap cut the tunnel."""
        cap = _CapFlag()
        tasks = {
            asyncio.ensure_future(self._pump(client_reader, up_writer, cap)),
            asyncio.ensure_future(self._pump(up_reader, client_writer, cap)),
        }
        try:
            _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if pending and not cap.hit:
                await asyncio.wait(pending, timeout=_HALF_CLOSE_GRACE_S)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return cap.hit

    async def _pump(
        self,
        source: asyncio.StreamReader,
        sink: asyncio.StreamWriter,
        cap: _CapFlag,
        *,
        idle_timeout_s: float | None = None,
    ) -> None:
        """Copy source -> sink until EOF (then half-close sink), until the byte cap is hit, or
        until ``idle_timeout_s`` passes without data (None = no idle limit)."""
        try:
            while True:
                if idle_timeout_s is None:
                    data = await source.read(_CHUNK_BYTES)
                else:
                    data = await asyncio.wait_for(source.read(_CHUNK_BYTES), timeout=idle_timeout_s)
                if not data:
                    break
                if not self._consume_bytes(len(data)):
                    cap.hit = True
                    return
                sink.write(data)
                await sink.drain()
            if sink.can_write_eof():
                sink.write_eof()
        except (OSError, RuntimeError, TimeoutError):
            return

    # -- plain HTTP (FIXTURE only) -----------------------------------------------------------

    async def _handle_http(self, request: _Request, writer: asyncio.StreamWriter) -> None:
        head_only = request.method == "HEAD"
        target = _parse_absolute_target(request.target)
        if target is None:
            await self._block(writer, "", 0, BAD_REQUEST, "http", head_only=head_only)
            return
        scheme, host, port, origin_form = target
        if self._policy.mode is RunMode.LIVE or scheme != "http":
            await self._block(writer, host, port, SCHEME, "http", head_only=head_only)
            return
        mapped = None
        if host in self._approved and not is_ip_literal(host):
            mapped = self._fixture_target(host)
        if mapped is None:
            await self._block(writer, host, port, HOST_NOT_APPROVED, "http", head_only=head_only)
            return
        if port != mapped[1]:
            await self._block(writer, host, port, BAD_PORT, "http", head_only=head_only)
            return
        if request.method not in ("GET", "HEAD"):
            await self._block(writer, host, port, METHOD, "http")
            return
        if _has_body(request.headers):
            await self._block(writer, host, port, BAD_REQUEST, "http", head_only=head_only)
            return
        self._record(host, port, True, ALLOWED, "http")
        await self._forward_http(request, writer, host, port, origin_form, mapped)

    async def _forward_http(
        self,
        request: _Request,
        writer: asyncio.StreamWriter,
        host: str,
        port: int,
        origin_form: str,
        mapped: tuple[str, int],
    ) -> None:
        upstream = await self._open_upstream(*mapped)
        if upstream is None:
            await _respond(writer, 502, _BAD_GATEWAY_BODY, head_only=request.method == "HEAD")
            return
        up_reader, up_writer = upstream
        self._writers.add(up_writer)
        try:
            upstream_head = _build_upstream_head(request, host, port, origin_form)
            if not self._consume_bytes(len(upstream_head)):
                await self._block(writer, host, port, BYTE_CAP, "http")
                return
            up_writer.write(upstream_head)
            await asyncio.wait_for(up_writer.drain(), timeout=_WRITE_TIMEOUT_S)
            try:
                response_head = await asyncio.wait_for(
                    up_reader.readuntil(b"\r\n\r\n"), timeout=_UPSTREAM_HEAD_TIMEOUT_S
                )
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
                response_head = b""
            rewritten = _rewrite_response_head(response_head) if response_head else None
            if rewritten is None:
                await _respond(writer, 502, _BAD_GATEWAY_BODY)
                return
            if not self._consume_bytes(len(rewritten)):
                await self._block(writer, host, port, BYTE_CAP, "http")
                return
            writer.write(rewritten)
            await asyncio.wait_for(writer.drain(), timeout=_WRITE_TIMEOUT_S)
            cap = _CapFlag()
            # Bounded idle wait: an origin that ignores "Connection: close" cannot pin the handler.
            await self._pump(up_reader, writer, cap, idle_timeout_s=_UPSTREAM_IDLE_TIMEOUT_S)
            if cap.hit:
                self._record(host, port, False, BYTE_CAP, "http")
        except (OSError, RuntimeError, TimeoutError):
            return
        finally:
            self._writers.discard(up_writer)
            _abort(up_writer)


def _reason_header(reason: str) -> tuple[str, ...]:
    return (f"X-Shipcheck-Egress: {reason}",)


# ----------------------------------------------------------------------------------------------
# Synchronous wrapper
# ----------------------------------------------------------------------------------------------


class ProxyThread:
    """Run an :class:`EgressProxy` on its own event loop in a daemon thread (for sync callers).

    ``start()`` returns (host, port); ``stop()`` closes every tunnel, stops the loop and joins the
    thread (idempotent). The same instance may be started again after ``stop()``; every start uses
    a fresh EgressProxy, and ``events()``/``blocked_count()``/``request_count()`` report the most
    recent run (also after it stopped).
    """

    def __init__(
        self,
        policy: EgressPolicy,
        resolver: Resolver | None = None,
        *,
        connector: Connector | None = None,
        bind_host: str = "127.0.0.1",
    ) -> None:
        if not isinstance(policy, EgressPolicy):
            raise TypeError("policy must be an EgressPolicy")
        _require_loopback(bind_host)
        self._policy = policy
        self._resolver = resolver
        self._connector = connector
        self._bind_host = bind_host
        self._lock = threading.Lock()
        self._proxy: EgressProxy | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int] | None:
        proxy = self._proxy
        return proxy.address if proxy is not None and self._thread is not None else None

    def start(self) -> tuple[str, int]:
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("ProxyThread is already running")
            proxy = EgressProxy(
                self._policy, resolver=self._resolver, connector=self._connector, bind_host=self._bind_host
            )
            loop = asyncio.new_event_loop()
            thread = threading.Thread(
                target=_run_loop, args=(loop,), name="shipcheck-egress-proxy", daemon=True
            )
            thread.start()
            future = asyncio.run_coroutine_threadsafe(proxy.start(), loop)
            try:
                address = future.result(timeout=_THREAD_TIMEOUT_S)
            except BaseException:
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=_THREAD_TIMEOUT_S)
                raise
            self._proxy, self._loop, self._thread = proxy, loop, thread
            return address

    def stop(self) -> None:
        with self._lock:
            proxy, loop, thread = self._proxy, self._loop, self._thread
            if proxy is None or loop is None or thread is None:
                return
            try:
                future = asyncio.run_coroutine_threadsafe(proxy.stop(), loop)
                future.result(timeout=_THREAD_TIMEOUT_S)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=_THREAD_TIMEOUT_S)
                self._loop = None
                self._thread = None

    def __enter__(self) -> ProxyThread:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def events(self) -> list[EgressDecision]:
        return self._proxy.events() if self._proxy is not None else []

    def blocked_count(self) -> int:
        return self._proxy.blocked_count() if self._proxy is not None else 0

    def request_count(self) -> int:
        return self._proxy.request_count() if self._proxy is not None else 0


def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Thread body: run ``loop`` until stopped, then cancel leftovers and close it in-thread."""
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor(timeout=_STOP_TIMEOUT_S))
        finally:
            asyncio.set_event_loop(None)
            loop.close()
