"""Unit tests for app.security.egress_proxy: the browser's only network path (Directive F).

No internet: every upstream is a local 127.0.0.1 server. LIVE-mode tests inject a scripted resolver
and a recording connector, so "public" addresses are only ever recorded, never contacted. Values
that must not leak into the event log are generated at runtime.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import http.server
import secrets
import socket
import threading
from collections.abc import AsyncIterator, Iterator

import pytest

from app.domain.models import EgressDecision, RunMode
from app.security import egress_proxy
from app.security.egress_proxy import (
    BLOCKED_BODY,
    DEMO_FIXTURE_KEY,
    EgressPolicy,
    EgressProxy,
    ProxyThread,
)

FIXTURE_HOST = "demo-abc123.fixture.test"
LIVE_HOST = "shop.example.com"
PUBLIC_IP = "93.184.216.34"  # only ever recorded by RecordingConnector, never contacted
SCENARIO_TIMEOUT_S = 20


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=SCENARIO_TIMEOUT_S))


# ----------------------------------------------------------------------------------------------
# Local servers and helpers
# ----------------------------------------------------------------------------------------------


class Origin:
    """Minimal HTTP/1.1 origin on 127.0.0.1: records each request head and answers 200."""

    def __init__(
        self, body: bytes = b"hello from the fixture", raw_response: bytes | None = None, hold_open: bool = False
    ) -> None:
        self.body = body
        self.raw_response = raw_response
        self.hold_open = hold_open  # ignore "Connection: close" and keep the socket open after replying
        self.heads: list[str] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._release = asyncio.Event()

    async def __aenter__(self) -> Origin:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._release.set()
        self._server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._server.wait_closed(), 5)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            self.heads.append(head)
            if self.raw_response is not None:
                writer.write(self.raw_response)
            else:
                body = b"" if head.startswith("HEAD ") else self.body
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: keep-alive\r\n"
                    b"Keep-Alive: timeout=5\r\nContent-Length: %d\r\n\r\n" % len(self.body) + body
                )
            await writer.drain()
            if self.hold_open:
                await self._release.wait()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


class Echo:
    """TCP echo server on 127.0.0.1 (stands in for a TLS origin behind a CONNECT tunnel)."""

    def __init__(self) -> None:
        self.port = 0
        self._server: asyncio.Server | None = None

    async def __aenter__(self) -> Echo:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._server.wait_closed(), 5)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()


class RecordingConnector:
    """Records every (ip, port) the proxy dials. Without a redirect it refuses (no internet)."""

    def __init__(self, redirect_port: int | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.redirect_port = redirect_port

    async def __call__(self, ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.calls.append((ip, port))
        if self.redirect_port is None:
            raise ConnectionRefusedError("test connector never reaches the internet")
        return await asyncio.open_connection("127.0.0.1", self.redirect_port)


class ScriptedResolver:
    """Returns answers[i] on the i-th call (the last answer repeats) and records every call."""

    def __init__(self, *answers: list[str]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, host: str) -> list[str]:
        self.calls.append(host)
        return list(self.answers[min(len(self.calls), len(self.answers)) - 1])


@contextlib.asynccontextmanager
async def proxy_running(policy: EgressPolicy, **kwargs: object) -> AsyncIterator[tuple[EgressProxy, int]]:
    proxy = EgressProxy(policy, **kwargs)  # type: ignore[arg-type]
    _host, port = await proxy.start()
    try:
        yield proxy, port
    finally:
        await proxy.stop()


async def exchange(port: int, payload: bytes, *, half_close: bool = False) -> bytes:
    """Send ``payload`` to the proxy and read until the proxy closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        if half_close:
            writer.write_eof()
        return await asyncio.wait_for(reader.read(), timeout=10)
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def open_tunnel(port: int, host: str, target_port: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(connect(host, target_port))
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
    return head, reader, writer


async def close_quietly(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()


def fixture_policy(port: int, **overrides: object) -> EgressPolicy:
    values: dict[str, object] = {
        "mode": RunMode.FIXTURE,
        "navigation_hosts": frozenset({FIXTURE_HOST}),
        "fixture_map": {FIXTURE_HOST: ("127.0.0.1", port)},
    }
    values.update(overrides)
    return EgressPolicy(**values)  # type: ignore[arg-type]


def live_policy(**overrides: object) -> EgressPolicy:
    values: dict[str, object] = {"mode": RunMode.LIVE, "navigation_hosts": frozenset({LIVE_HOST})}
    values.update(overrides)
    return EgressPolicy(**values)  # type: ignore[arg-type]


def request(host: str, port: int | None, path: str = "/", method: str = "GET", extra: str = "") -> bytes:
    authority = host if port is None else f"{host}:{port}"
    return f"{method} http://{authority}{path} HTTP/1.1\r\nHost: {authority}\r\n{extra}\r\n".encode()


def connect(host: str, port: int) -> bytes:
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


def status_of(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


def head_of(response: bytes) -> str:
    return response.split(b"\r\n\r\n", 1)[0].decode("latin-1")


def body_of(response: bytes) -> bytes:
    return response.split(b"\r\n\r\n", 1)[1]


def decisions(events: list[EgressDecision]) -> list[tuple[str, int, bool, str, str]]:
    return [(e.host, e.port, e.allowed, e.reason, e.kind) for e in events]


def assert_blocked(response: bytes, status: int = 403) -> None:
    assert status_of(response) == status
    assert body_of(response) == BLOCKED_BODY
    assert "connection: close" in head_of(response).lower()


# ----------------------------------------------------------------------------------------------
# FIXTURE mode: plain HTTP
# ----------------------------------------------------------------------------------------------


def test_fixture_get_is_forwarded_in_origin_form_with_connection_close() -> None:
    proxy_credential = base64.b64encode(secrets.token_bytes(9)).decode()
    extra = (
        f"Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic {proxy_credential}\r\nKeep-Alive: 300\r\n"
        "Connection: keep-alive, X-Drop-Me\r\nX-Drop-Me: 1\r\nUpgrade: websocket\r\nX-Keep: yes\r\n"
    )

    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                response = await exchange(port, request(FIXTURE_HOST, origin.port, "/hello?x=1", extra=extra))
                return origin.port, response, origin.heads, proxy.events()

    origin_port, response, heads, events = run(scenario())
    assert status_of(response) == 200
    assert body_of(response) == b"hello from the fixture"
    response_head = head_of(response).lower()
    assert "connection: close" in response_head and "keep-alive" not in response_head
    assert len(heads) == 1
    upstream = heads[0]
    lines = upstream.split("\r\n")
    assert lines[0] == "GET /hello?x=1 HTTP/1.1"
    assert f"Host: {FIXTURE_HOST}:{origin_port}" in lines
    assert "Connection: close" in lines and "X-Keep: yes" in lines
    for dropped in ("Proxy-Connection", "Proxy-Authorization", "Keep-Alive", "X-Drop-Me", "Upgrade"):
        assert f"{dropped}:" not in upstream
    assert proxy_credential not in upstream
    assert decisions(events) == [(FIXTURE_HOST, origin_port, True, "ALLOWED", "http")]


def test_fixture_head_is_forwarded() -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                response = await exchange(port, request(FIXTURE_HOST, origin.port, method="HEAD"))
                return response, origin.heads, proxy.events()

    response, heads, events = run(scenario())
    assert status_of(response) == 200 and body_of(response) == b""
    assert heads[0].startswith("HEAD / HTTP/1.1\r\n")
    assert [e.reason for e in events] == ["ALLOWED"]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"])
def test_fixture_non_read_methods_get_405_and_never_reach_the_origin(method: str) -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                payload = request(FIXTURE_HOST, origin.port, "/form", method=method, extra="Content-Length: 4\r\n")
                response = await exchange(port, payload + b"data")
                return origin.port, response, origin.heads, proxy.events()

    origin_port, response, heads, events = run(scenario())
    assert_blocked(response, 405)
    assert "Allow: GET, HEAD" in head_of(response)
    assert heads == []
    assert decisions(events) == [(FIXTURE_HOST, origin_port, False, "METHOD", "http")]


def test_fixture_unknown_host_is_403_host_not_approved() -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                response = await exchange(port, request("unknown.fixture.test", origin.port))
                return origin.port, response, origin.heads, proxy.events(), proxy.blocked_count()

    origin_port, response, heads, events, blocked = run(scenario())
    assert_blocked(response)
    assert "X-Shipcheck-Egress: HOST_NOT_APPROVED" in head_of(response)
    assert heads == []
    assert decisions(events) == [("unknown.fixture.test", origin_port, False, "HOST_NOT_APPROVED", "http")]
    assert blocked == 1


def test_fixture_mapped_host_must_also_be_approved() -> None:
    async def scenario():
        async with Origin() as origin:
            mapping = {FIXTURE_HOST: ("127.0.0.1", origin.port), "other-site.fixture.test": ("127.0.0.1", origin.port)}
            async with proxy_running(fixture_policy(origin.port, fixture_map=mapping)) as (proxy, port):
                response = await exchange(port, request("other-site.fixture.test", origin.port))
                return response, origin.heads, proxy.events()

    response, heads, events = run(scenario())
    assert_blocked(response)
    assert heads == [] and [e.reason for e in events] == ["HOST_NOT_APPROVED"]


def test_fixture_approved_host_must_also_be_mapped() -> None:
    async def scenario():
        async with Origin() as origin:
            policy = fixture_policy(origin.port, navigation_hosts=frozenset({FIXTURE_HOST, "unmapped.fixture.test"}))
            async with proxy_running(policy) as (proxy, port):
                response = await exchange(port, request("unmapped.fixture.test", origin.port))
                return response, proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert [e.reason for e in events] == ["HOST_NOT_APPROVED"]


def test_fixture_subresource_host_is_allowed() -> None:
    async def scenario():
        async with Origin() as origin:
            mapping = {FIXTURE_HOST: ("127.0.0.1", origin.port), "cdn.fixture.test": ("127.0.0.1", origin.port)}
            policy = fixture_policy(origin.port, fixture_map=mapping, subresource_hosts=frozenset({"cdn.fixture.test"}))
            async with proxy_running(policy) as (proxy, port):
                response = await exchange(port, request("cdn.fixture.test", origin.port, "/app.css"))
                return response, proxy.events()

    response, events = run(scenario())
    assert status_of(response) == 200
    assert [(e.host, e.reason) for e in events] == [("cdn.fixture.test", "ALLOWED")]


def test_fixture_wrong_or_default_port_is_bad_port() -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                wrong = 1 if origin.port != 1 else 2
                explicit = await exchange(port, request(FIXTURE_HOST, wrong))
                default = await exchange(port, request(FIXTURE_HOST, None))  # implies port 80
                return wrong, explicit, default, origin.heads, proxy.events()

    wrong, explicit, default, heads, events = run(scenario())
    assert_blocked(explicit)
    assert_blocked(default)
    assert heads == []
    assert decisions(events) == [
        (FIXTURE_HOST, wrong, False, "BAD_PORT", "http"),
        (FIXTURE_HOST, 80, False, "BAD_PORT", "http"),
    ]


def test_fixture_demo_pattern_maps_to_the_wildcard_target() -> None:
    demo_ok = "demo-xyz789abc.fixture.test"
    demo_short = "demo-short.fixture.test"  # 5 characters after "demo-": outside the pattern

    async def scenario(pattern: bool):
        async with Origin() as origin:
            policy = EgressPolicy(
                mode=RunMode.FIXTURE,
                navigation_hosts=frozenset({demo_ok, demo_short}),
                fixture_map={DEMO_FIXTURE_KEY: ("127.0.0.1", origin.port)},
                demo_host_pattern=pattern,
            )
            async with proxy_running(policy) as (proxy, port):
                ok = await exchange(port, request(demo_ok, origin.port))
                short = await exchange(port, request(demo_short, origin.port))
                return ok, short, proxy.events()

    ok, short, events = run(scenario(True))
    assert status_of(ok) == 200
    assert_blocked(short)
    assert [e.reason for e in events] == ["ALLOWED", "HOST_NOT_APPROVED"]

    ok, short, events = run(scenario(False))
    assert_blocked(ok)
    assert [e.reason for e in events] == ["HOST_NOT_APPROVED", "HOST_NOT_APPROVED"]


@pytest.mark.parametrize("scheme", ["https", "ftp", "ws"])
def test_fixture_non_http_absolute_form_is_scheme(scheme: str) -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                payload = f"GET {scheme}://{FIXTURE_HOST}:{origin.port}/ HTTP/1.1\r\n\r\n".encode()
                return await exchange(port, payload), origin.heads, proxy.events()

    response, heads, events = run(scenario())
    assert_blocked(response)
    assert heads == [] and [(e.reason, e.kind) for e in events] == [("SCHEME", "http")]


def test_methods_are_case_sensitive_so_lowercase_get_is_405() -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                response = await exchange(port, request(FIXTURE_HOST, origin.port, method="get"))
                return response, origin.heads, proxy.events()

    response, heads, events = run(scenario())
    assert_blocked(response, 405)
    assert heads == [] and [e.reason for e in events] == ["METHOD"]


@pytest.mark.parametrize("body_header", ["Content-Length: 5\r\n", "Transfer-Encoding: chunked\r\n"])
def test_fixture_get_with_a_body_is_bad_request(body_header: str) -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                payload = request(FIXTURE_HOST, origin.port, extra=body_header) + b"hello"
                return await exchange(port, payload), origin.heads, proxy.events()

    response, heads, events = run(scenario())
    assert_blocked(response, 400)
    assert heads == [] and [e.reason for e in events] == ["BAD_REQUEST"]


def test_blocked_head_request_gets_no_body() -> None:
    async def scenario():
        async with proxy_running(fixture_policy(9)) as (_proxy, port):
            return await exchange(port, request("unknown.fixture.test", 9, method="HEAD"))

    response = run(scenario())
    assert status_of(response) == 403 and body_of(response) == b""


def test_fixture_upstream_connect_failure_is_502() -> None:
    connector = RecordingConnector()

    async def scenario():
        async with proxy_running(fixture_policy(4321), connector=connector) as (proxy, port):
            return await exchange(port, request(FIXTURE_HOST, 4321)), proxy.events()

    response, events = run(scenario())
    assert status_of(response) == 502
    assert connector.calls == [("127.0.0.1", 4321)]
    assert [e.reason for e in events] == ["ALLOWED"]


@pytest.mark.parametrize(
    "raw_response",
    [b"NOT HTTP AT ALL\r\n\r\n", b"HTTP/1.1 200 OK\r\nbroken header line\r\n\r\n", b""],
)
def test_fixture_non_http_upstream_response_is_502(raw_response: bytes) -> None:
    async def scenario():
        async with Origin(raw_response=raw_response) as origin:
            async with proxy_running(fixture_policy(origin.port)) as (_proxy, port):
                return await exchange(port, request(FIXTURE_HOST, origin.port))

    assert status_of(run(scenario())) == 502


# ----------------------------------------------------------------------------------------------
# FIXTURE mode: CONNECT
# ----------------------------------------------------------------------------------------------


def test_fixture_connect_tunnels_to_the_mapped_target() -> None:
    async def scenario():
        async with Echo() as echo:
            async with proxy_running(fixture_policy(echo.port)) as (proxy, port):
                head, reader, writer = await open_tunnel(port, FIXTURE_HOST, echo.port)
                writer.write(b"ping")
                await writer.drain()
                echoed = await asyncio.wait_for(reader.readexactly(4), 5)
                await close_quietly(writer)
                return echo.port, head, echoed, proxy.events()

    echo_port, head, echoed, events = run(scenario())
    assert head.startswith(b"HTTP/1.1 200 ")
    assert echoed == b"ping"
    assert decisions(events) == [(FIXTURE_HOST, echo_port, True, "ALLOWED", "connect")]


def test_fixture_connect_wrong_port_or_unknown_host_is_blocked() -> None:
    async def scenario():
        async with Echo() as echo:
            async with proxy_running(fixture_policy(echo.port)) as (proxy, port):
                wrong_port = await exchange(port, connect(FIXTURE_HOST, 443))
                unknown = await exchange(port, connect("unknown.fixture.test", echo.port))
                return wrong_port, unknown, proxy.events()

    wrong_port, unknown, events = run(scenario())
    assert_blocked(wrong_port)
    assert_blocked(unknown)
    assert [(e.reason, e.kind) for e in events] == [("BAD_PORT", "connect"), ("HOST_NOT_APPROVED", "connect")]


# ----------------------------------------------------------------------------------------------
# LIVE mode
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["100.64.0.1"],
        ["0.0.0.0"],
        ["::1"],
        ["fd00::1"],
        ["::ffff:10.0.0.5"],
        ["64:ff9b::a9fe:a9fe"],
    ],
)
def test_live_connect_resolving_to_a_private_address_is_blocked(answer: list[str]) -> None:
    resolver = ScriptedResolver(answer)
    connector = RecordingConnector()

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (proxy, port):
            return await exchange(port, connect(LIVE_HOST, 443)), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert decisions(events) == [(LIVE_HOST, 443, False, "PRIVATE_ADDRESS", "dns")]
    assert resolver.calls == [LIVE_HOST]
    assert connector.calls == []


@pytest.mark.parametrize("answer", [[PUBLIC_IP, "10.0.0.5"], ["10.0.0.5", PUBLIC_IP], [PUBLIC_IP, "::1"]])
def test_live_connect_with_any_private_answer_is_blocked(answer: list[str]) -> None:
    connector = RecordingConnector()

    async def scenario():
        async with proxy_running(live_policy(), resolver=ScriptedResolver(answer), connector=connector) as (proxy, port):
            return await exchange(port, connect(LIVE_HOST, 443)), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert [e.reason for e in events] == ["PRIVATE_ADDRESS"]
    assert connector.calls == []


def test_live_dns_rebinding_cannot_redirect_a_tunnel() -> None:
    # First answer public, every later answer private (classic DNS rebinding).
    resolver = ScriptedResolver([PUBLIC_IP], ["127.0.0.1"])
    connector = RecordingConnector()  # refuses: the pinned public address is never really contacted

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (proxy, port):
            first = await exchange(port, connect(LIVE_HOST, 443))
            after_first = (list(resolver.calls), list(connector.calls))
            second = await exchange(port, connect(LIVE_HOST, 443))
            return first, after_first, second, proxy.events()

    first, (calls_after_first, dials_after_first), second, events = run(scenario())
    assert status_of(first) == 502  # allowed by policy; the recording connector refused
    assert calls_after_first == [LIVE_HOST]  # resolved exactly once for the first tunnel
    assert dials_after_first == [(PUBLIC_IP, 443)]  # dialled the pinned, validated address
    assert_blocked(second)
    assert resolver.calls == [LIVE_HOST, LIVE_HOST]  # one resolution per tunnel
    assert connector.calls == [(PUBLIC_IP, 443)]  # the rebound private address was never dialled
    assert decisions(events) == [
        (LIVE_HOST, 443, True, "ALLOWED", "connect"),
        (LIVE_HOST, 443, False, "PRIVATE_ADDRESS", "dns"),
    ]


def test_live_tunnel_splices_bytes_to_the_pinned_address_without_re_resolving() -> None:
    resolver = ScriptedResolver([PUBLIC_IP, "2606:4700:4700::1111"], ["10.0.0.5"])

    async def scenario():
        async with Echo() as echo:
            connector = RecordingConnector(redirect_port=echo.port)
            async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (proxy, port):
                head, reader, writer = await open_tunnel(port, LIVE_HOST, 443)
                echoed = []
                for message in (b"client hello", b"application data", b"close notify"):
                    writer.write(message)
                    await writer.drain()
                    echoed.append(await asyncio.wait_for(reader.readexactly(len(message)), 5))
                await close_quietly(writer)
                return head, echoed, connector.calls, proxy.events(), proxy.bytes_relayed()

    head, echoed, dials, events, relayed = run(scenario())
    assert head.startswith(b"HTTP/1.1 200 ")
    assert echoed == [b"client hello", b"application data", b"close notify"]
    assert resolver.calls == [LIVE_HOST]  # never re-resolved while the tunnel was in use
    assert dials == [(PUBLIC_IP, 443)]  # FIRST validated address
    assert decisions(events) == [(LIVE_HOST, 443, True, "ALLOWED", "connect")]
    assert relayed == 2 * len(b"client helloapplication dataclose notify")


def test_live_pins_the_canonical_form_of_an_ipv6_answer() -> None:
    connector = RecordingConnector()
    resolver = ScriptedResolver(["2606:4700:4700:0:0:0:0:1111"])

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (_proxy, port):
            return await exchange(port, connect(LIVE_HOST, 443))

    assert status_of(run(scenario())) == 502
    assert connector.calls == [("2606:4700:4700::1111", 443)]


def test_live_connect_to_an_unapproved_host_is_never_resolved() -> None:
    resolver = ScriptedResolver([PUBLIC_IP])

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver) as (proxy, port):
            return await exchange(port, connect("tracker.example.net", 443)), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert decisions(events) == [("tracker.example.net", 443, False, "HOST_NOT_APPROVED", "connect")]
    assert resolver.calls == []


@pytest.mark.parametrize("bad_port", [8443, 80, 22])
def test_live_connect_to_a_non_443_port_is_bad_port(bad_port: int) -> None:
    resolver = ScriptedResolver([PUBLIC_IP])

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver) as (proxy, port):
            return await exchange(port, connect(LIVE_HOST, bad_port)), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert decisions(events) == [(LIVE_HOST, bad_port, False, "BAD_PORT", "connect")]
    assert resolver.calls == []


@pytest.mark.parametrize("target", [f"{PUBLIC_IP}:443", "[2606:4700:4700::1111]:443", "2130706433:443"])
def test_live_connect_to_an_ip_literal_is_not_approved(target: str) -> None:
    resolver = ScriptedResolver([PUBLIC_IP])
    connector = RecordingConnector()

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (proxy, port):
            payload = f"CONNECT {target} HTTP/1.1\r\n\r\n".encode()
            return await exchange(port, payload), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert [e.reason for e in events] == ["HOST_NOT_APPROVED"]
    assert resolver.calls == [] and connector.calls == []


@pytest.mark.parametrize("host", [LIVE_HOST, "elsewhere.example.org"])
def test_live_plain_http_is_scheme(host: str) -> None:
    resolver = ScriptedResolver([PUBLIC_IP])

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver) as (proxy, port):
            return await exchange(port, request(host, None, "/login?next=/admin")), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert decisions(events) == [(host, 80, False, "SCHEME", "http")]
    assert resolver.calls == []


def _raise_gaierror(_host: str) -> list[str]:
    raise socket.gaierror("simulated NXDOMAIN")


async def _slow_resolver(_host: str) -> list[str]:
    await asyncio.sleep(5)
    return [PUBLIC_IP]


@pytest.mark.parametrize(
    "resolver",
    [
        _raise_gaierror,
        lambda _host: [],
        lambda _host: None,
        lambda _host: PUBLIC_IP,  # a bare string is not a list of addresses
        lambda _host: ["not-an-ip"],
        lambda _host: ["0x7f000001"],  # ambiguous notation is never dialled
        lambda _host: [PUBLIC_IP, "010.8.8.8"],
        lambda _host: [PUBLIC_IP] * 65,  # absurd answer size
        _slow_resolver,  # exceeds connect_timeout_s
    ],
)
def test_live_resolution_failures_are_dns_failed(resolver) -> None:
    connector = RecordingConnector()

    async def scenario():
        policy = live_policy(connect_timeout_s=0.2)
        async with proxy_running(policy, resolver=resolver, connector=connector) as (proxy, port):
            return await exchange(port, connect(LIVE_HOST, 443)), proxy.events()

    response, events = run(scenario())
    assert_blocked(response)
    assert decisions(events) == [(LIVE_HOST, 443, False, "DNS_FAILED", "dns")]
    assert connector.calls == []


def test_live_async_resolver_is_supported() -> None:
    connector = RecordingConnector()

    async def resolver(host: str) -> list[str]:
        await asyncio.sleep(0)
        return [PUBLIC_IP]

    async def scenario():
        async with proxy_running(live_policy(), resolver=resolver, connector=connector) as (proxy, port):
            return await exchange(port, connect(LIVE_HOST, 443)), proxy.events()

    response, events = run(scenario())
    assert status_of(response) == 502
    assert [e.reason for e in events] == ["ALLOWED"]
    assert connector.calls == [(PUBLIC_IP, 443)]


# ----------------------------------------------------------------------------------------------
# Caps
# ----------------------------------------------------------------------------------------------


def test_request_cap_blocks_excess_requests_and_bounds_the_event_log() -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port, max_requests=2)) as (proxy, port):
                responses = [await exchange(port, request(FIXTURE_HOST, origin.port)) for _ in range(4)]
                return responses, origin.heads, proxy.events(), proxy.request_count(), proxy.blocked_count()

    responses, heads, events, requests, blocked = run(scenario())
    assert [status_of(r) for r in responses] == [200, 200, 403, 403]
    assert_blocked(responses[2])
    assert "X-Shipcheck-Egress: REQUEST_CAP" in head_of(responses[3])
    assert len(heads) == 2
    assert [e.reason for e in events] == ["ALLOWED", "ALLOWED", "REQUEST_CAP"]
    assert events[-1].host == FIXTURE_HOST and events[-1].allowed is False
    assert requests == 4 and blocked == 2


def test_byte_cap_cuts_the_stream_and_refuses_later_requests() -> None:
    async def scenario():
        async with Origin(body=b"x" * 50_000) as origin:
            async with proxy_running(fixture_policy(origin.port, max_bytes=10_000)) as (proxy, port):
                first = await exchange(port, request(FIXTURE_HOST, origin.port))
                second = await exchange(port, request(FIXTURE_HOST, origin.port))
                return first, second, proxy.events(), proxy.bytes_relayed()

    first, second, events, relayed = run(scenario())
    assert status_of(first) == 200
    assert len(body_of(first)) < 10_000  # stream cut, the 50 kB body was never fully relayed
    assert_blocked(second)
    assert [e.reason for e in events] == ["ALLOWED", "BYTE_CAP", "BYTE_CAP"]
    assert relayed <= 10_000


def test_byte_cap_cuts_a_connect_tunnel() -> None:
    async def scenario():
        async with Echo() as echo:
            async with proxy_running(fixture_policy(echo.port, max_bytes=1_000)) as (proxy, port):
                _head, reader, writer = await open_tunnel(port, FIXTURE_HOST, echo.port)
                writer.write(b"a" * 400)
                await writer.drain()
                echoed = await asyncio.wait_for(reader.readexactly(400), 5)
                writer.write(b"b" * 400)  # 800 + 400 + echo would exceed 1000
                await writer.drain()
                rest = b""
                with contextlib.suppress(ConnectionError):
                    rest = await asyncio.wait_for(reader.read(), 5)
                await close_quietly(writer)
                return echoed, rest, proxy.events(), proxy.bytes_relayed()

    echoed, rest, events, relayed = run(scenario())
    assert echoed == b"a" * 400
    assert len(rest) < 400
    assert [e.reason for e in events] == ["ALLOWED", "BYTE_CAP"]
    assert relayed <= 1_000


# ----------------------------------------------------------------------------------------------
# Robustness
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        b"GARBAGE\r\n\r\n",
        b"GET\r\n\r\n",
        b"\r\n\r\n",
        b"GET http://x/ HTTP/9.9\r\n\r\n",
        b"GET  http://x/ HTTP/1.1\r\n\r\n",
        b"GET http://x/ HTTP/1.1 extra\r\n\r\n",
        b"CONNECT no-port-here HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:99999 HTTP/1.1\r\n\r\n",
        b"CONNECT exa%mple.com:443 HTTP/1.1\r\n\r\n",
        b"CONNECT [::1:443 HTTP/1.1\r\n\r\n",
        b"GET http://demo/ HTTP/1.1\r\n folded: header\r\n\r\n",
        b"GET http://demo/ HTTP/1.1\r\nBad Header: x\r\n\r\n",
        b"GET http://demo/ HTTP/1.1\r\nX: a\nInjected: b\r\n\r\n",
        b"GET http://demo/ HTTP/1.1\r\nX: a\rb\r\n\r\n",
        b"\x16\x03\x01\x00\xa5\x01\x00\x00\xa1\x03\x03" + bytes(range(256)) + b"\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: demo\r\n\r\n",  # origin-form: not a proxy request
        b"GET http://user:pw@demo-abc123.fixture.test:1/ HTTP/1.1\r\n\r\n",
        b"GET http:///nohost HTTP/1.1\r\n\r\n",
        b"GET http://bad host/ HTTP/1.1\r\n\r\n",
        b"GET http://demo\xff/ HTTP/1.1\r\n\r\n",
    ],
)
def test_malformed_requests_get_400_and_the_proxy_keeps_serving(payload: bytes) -> None:
    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (proxy, port):
                bad = await exchange(port, payload)
                good = await exchange(port, request(FIXTURE_HOST, origin.port))
                return bad, good, proxy.events()

    bad, good, events = run(scenario())
    assert_blocked(bad, 400)
    assert status_of(good) == 200
    assert [e.reason for e in events] == ["BAD_REQUEST", "ALLOWED"]
    assert events[0].host == "" and events[0].allowed is False


def test_truncated_and_oversized_heads_are_bad_requests() -> None:
    async def scenario():
        async with proxy_running(fixture_policy(9)) as (proxy, port):
            truncated = await exchange(port, b"GET http://x/ HTTP/1.1\r\nHost: x", half_close=True)
            oversized = await exchange(port, b"GET http://x/ HTTP/1.1\r\nX-Big: " + b"a" * 70_000 + b"\r\n\r\n")
            return truncated, oversized, proxy.events()

    truncated, oversized, events = run(scenario())
    assert_blocked(truncated, 400)
    assert_blocked(oversized, 400)
    assert [e.reason for e in events] == ["BAD_REQUEST", "BAD_REQUEST"]


def test_idle_connections_are_not_requests() -> None:
    async def scenario():
        async with proxy_running(fixture_policy(9)) as (proxy, port):
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await close_quietly(writer)
            await asyncio.sleep(0.3)
            return proxy.events(), proxy.request_count(), proxy.blocked_count()

    assert run(scenario()) == ([], 0, 0)


def test_events_never_contain_paths_or_query_strings() -> None:
    marker = secrets.token_hex(8)

    async def scenario():
        async with Origin() as origin:
            async with proxy_running(fixture_policy(origin.port)) as (fixture_proxy, port):
                await exchange(port, request(FIXTURE_HOST, origin.port, f"/private/path?q={marker}"))
                await exchange(port, request("unknown.fixture.test", origin.port, f"/x?q={marker}"))
                await exchange(port, request(FIXTURE_HOST, origin.port, f"/f?q={marker}", method="POST"))
                await exchange(port, f"GET http://bad%3Fhost/?q={marker} HTTP/1.1\r\n\r\n".encode())
                await exchange(port, f"GET http://{FIXTURE_HOST}:{origin.port}?q={marker} HTTP/1.1\r\n\r\n".encode())
            async with proxy_running(live_policy(), resolver=ScriptedResolver(["10.0.0.5"])) as (live_proxy, port):
                await exchange(port, request(LIVE_HOST, None, f"/?q={marker}"))
                await exchange(port, connect(LIVE_HOST, 443))
            return fixture_proxy.events() + live_proxy.events()

    events = run(scenario())
    assert len(events) == 7
    for event in events:
        assert "?" not in event.host and "/" not in event.host and "=" not in event.host
        assert marker not in event.model_dump_json()


def test_stop_closes_open_tunnels() -> None:
    async def scenario():
        async with Echo() as echo:
            proxy = EgressProxy(fixture_policy(echo.port))
            _host, port = await proxy.start()
            _head, reader, writer = await open_tunnel(port, FIXTURE_HOST, echo.port)
            writer.write(b"ping")
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(4), 5) == b"ping"
            await asyncio.wait_for(proxy.stop(), 10)
            with contextlib.suppress(ConnectionError):
                leftover = await asyncio.wait_for(reader.read(), 5)  # EOF or reset, never a hang
                assert leftover == b""
            await close_quietly(writer)

    run(scenario())


def test_plain_http_stream_ends_when_an_origin_ignores_connection_close(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_proxy, "_UPSTREAM_IDLE_TIMEOUT_S", 0.3)

    async def scenario():
        async with Origin(hold_open=True) as origin:
            async with proxy_running(fixture_policy(origin.port)) as (_proxy, port):
                loop = asyncio.get_running_loop()
                started = loop.time()
                response = await exchange(port, request(FIXTURE_HOST, origin.port))
                return response, loop.time() - started

    response, elapsed = run(scenario())
    assert status_of(response) == 200 and body_of(response) == b"hello from the fixture"
    assert elapsed < 5  # bounded by the idle timeout, not by the origin closing


def test_lingering_close_still_closes_the_socket_when_cancelled() -> None:
    # Regression: stop() cancels handlers that may be inside the lingering close.
    async def scenario():
        release = asyncio.Event()

        async def hold(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await release.wait()  # never reads, never closes: the client side keeps lingering
            writer.close()

        server = await asyncio.start_server(hold, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        task = asyncio.ensure_future(egress_proxy._linger_close(reader, writer))
        await asyncio.sleep(0.05)
        still_lingering = not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        closing = writer.is_closing()
        release.set()
        server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), 5)
        return still_lingering, closing

    assert run(scenario()) == (True, True)


def test_proxy_can_only_be_started_once_and_stop_is_idempotent() -> None:
    async def scenario():
        proxy = EgressProxy(live_policy())
        host, port = await proxy.start()
        assert host == "127.0.0.1" and port > 0 and proxy.address == (host, port)
        try:
            with pytest.raises(RuntimeError):
                await proxy.start()
        finally:
            await proxy.stop()
            await proxy.stop()

    run(scenario())


# ----------------------------------------------------------------------------------------------
# Policy validation
# ----------------------------------------------------------------------------------------------


def test_policy_normalises_hosts_and_mode() -> None:
    policy = EgressPolicy(
        mode="LIVE",  # type: ignore[arg-type]
        navigation_hosts=frozenset({"Shop.Example.COM."}),
        subresource_hosts=frozenset({"CDN.example.com"}),
    )
    assert policy.mode is RunMode.LIVE
    assert policy.navigation_hosts == frozenset({"shop.example.com"})
    assert policy.subresource_hosts == frozenset({"cdn.example.com"})
    assert dict(policy.fixture_map) == {} and policy.demo_host_pattern is False
    assert (policy.max_requests, policy.max_bytes, policy.connect_timeout_s) == (200, 20_000_000, 10)


def test_policy_fixture_map_is_an_immutable_copy() -> None:
    source = {FIXTURE_HOST.upper(): ("127.0.0.1", 8080), "*.FIXTURE.TEST": ("::1", 8081)}
    policy = EgressPolicy(mode=RunMode.FIXTURE, navigation_hosts=frozenset({FIXTURE_HOST}), fixture_map=source)
    source[FIXTURE_HOST.upper()] = ("127.0.0.1", 9999)
    assert policy.fixture_map[FIXTURE_HOST] == ("127.0.0.1", 8080)
    assert policy.fixture_map[DEMO_FIXTURE_KEY] == ("::1", 8081)
    with pytest.raises(TypeError):
        policy.fixture_map["x"] = ("127.0.0.1", 1)  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.max_requests = 5  # type: ignore[misc]


def test_equal_policies_are_equal_and_hashable() -> None:
    def build() -> EgressPolicy:
        return EgressPolicy(
            mode=RunMode.FIXTURE,
            navigation_hosts=frozenset({FIXTURE_HOST}),
            fixture_map={FIXTURE_HOST: ("127.0.0.1", 8080), DEMO_FIXTURE_KEY: ("127.0.0.1", 8081)},
        )

    first, second = build(), build()
    assert first == second and hash(first) == hash(second)
    assert len({first, second}) == 1
    assert first != fixture_policy(8080, max_requests=3)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"navigation_hosts": frozenset({"8.8.8.8"})}, ValueError),
        ({"navigation_hosts": frozenset({"2130706433"})}, ValueError),
        ({"navigation_hosts": frozenset({"[::1]"})}, ValueError),
        ({"navigation_hosts": frozenset({"bad host"})}, ValueError),
        ({"navigation_hosts": "shop.example.com"}, TypeError),
        ({"subresource_hosts": frozenset({"a..b"})}, ValueError),
        ({"subresource_hosts": [3]}, TypeError),
        ({"fixture_map": {FIXTURE_HOST: (PUBLIC_IP, 80)}}, ValueError),  # FIXTURE never reaches the internet
        ({"fixture_map": {FIXTURE_HOST: ("localhost", 80)}}, ValueError),
        ({"fixture_map": {FIXTURE_HOST: ("127.0.0.1", 0)}}, ValueError),
        ({"fixture_map": {FIXTURE_HOST: ("127.0.0.1", 70_000)}}, ValueError),
        ({"fixture_map": {FIXTURE_HOST: ("127.0.0.1", True)}}, ValueError),
        ({"fixture_map": {FIXTURE_HOST: ("127.0.0.1",)}}, ValueError),
        ({"fixture_map": {"127.0.0.1": ("127.0.0.1", 80)}}, ValueError),
        ({"fixture_map": [(FIXTURE_HOST, ("127.0.0.1", 80))]}, TypeError),
        ({"max_requests": -1}, ValueError),
        ({"max_requests": True}, ValueError),
        ({"max_bytes": -1}, ValueError),
        ({"connect_timeout_s": 0}, ValueError),
        ({"connect_timeout_s": float("nan")}, ValueError),
        ({"connect_timeout_s": float("inf")}, ValueError),
        ({"mode": "SOMETIMES"}, ValueError),
        ({"demo_host_pattern": "yes"}, TypeError),
    ],
)
def test_policy_rejects_invalid_configuration(overrides: dict[str, object], error: type[Exception]) -> None:
    values: dict[str, object] = {"mode": RunMode.FIXTURE, "navigation_hosts": frozenset({FIXTURE_HOST})}
    values.update(overrides)
    with pytest.raises(error):
        EgressPolicy(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("bind_host", ["0.0.0.0", "192.168.1.10", "::", "localhost", "", None])
def test_proxy_only_binds_to_loopback(bind_host: object) -> None:
    with pytest.raises(ValueError):
        EgressProxy(live_policy(), bind_host=bind_host)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ProxyThread(live_policy(), bind_host=bind_host)  # type: ignore[arg-type]


def test_proxy_requires_a_policy() -> None:
    with pytest.raises(TypeError):
        EgressProxy({"mode": "LIVE"})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProxyThread(None)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# ProxyThread (synchronous callers)
# ----------------------------------------------------------------------------------------------


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        body = b"thread ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - keep test output quiet
        return


@contextlib.contextmanager
def threaded_origin() -> Iterator[int]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def sync_exchange(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(payload)
        chunks = []
        while data := sock.recv(65536):
            chunks.append(data)
    return b"".join(chunks)


def _proxy_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "shipcheck-egress-proxy" and t.is_alive()]


def test_proxy_thread_starts_and_stops_cleanly_many_times() -> None:
    with threaded_origin() as origin_port:
        policy = fixture_policy(origin_port)
        for _ in range(5):
            proxy = ProxyThread(policy)
            host, port = proxy.start()
            assert host == "127.0.0.1" and proxy.address == (host, port)
            response = sync_exchange(port, request(FIXTURE_HOST, origin_port))
            assert status_of(response) == 200 and body_of(response) == b"thread ok"
            proxy.stop()
            proxy.stop()  # idempotent
            assert proxy.address is None
            assert [e.reason for e in proxy.events()] == ["ALLOWED"]  # still readable after stop
        reusable = ProxyThread(policy)
        for _ in range(3):
            reusable.start()
            reusable.stop()
    assert _proxy_threads() == []


def test_proxy_thread_reports_blocked_requests_to_sync_callers() -> None:
    with ProxyThread(live_policy(), ScriptedResolver(["10.0.0.5"])) as proxy:
        address = proxy.address
        assert address is not None
        blocked_connect = sync_exchange(address[1], connect(LIVE_HOST, 443))
        blocked_http = sync_exchange(address[1], request(LIVE_HOST, None))
        assert status_of(blocked_connect) == 403 and status_of(blocked_http) == 403
        assert proxy.blocked_count() == 2 and proxy.request_count() == 2
        assert [e.reason for e in proxy.events()] == ["PRIVATE_ADDRESS", "SCHEME"]
    assert _proxy_threads() == []


def test_proxy_thread_cannot_start_twice() -> None:
    proxy = ProxyThread(live_policy())
    proxy.start()
    try:
        with pytest.raises(RuntimeError):
            proxy.start()
    finally:
        proxy.stop()
    assert _proxy_threads() == []
